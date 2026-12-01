from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
import json
import logging
import pytz

import requests
from django.conf import settings
from django.db import models
from django.db.models.expressions import RawSQL
from django.utils.text import slugify
from django.utils import timezone
from django.utils.functional import cached_property
from django.urls import reverse
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist

from django.db.models import Prefetch, Case, When, Value, Q, F, Subquery, OuterRef
from django.db.models.functions import Now, Cast
from opencivicdata.legislative.models import (
    EventMedia,
    EventAgendaItem,
    EventRelatedEntity,
    RelatedBill,
    BillVersion,
    BillAction,
)
from proxy_overrides.related import ProxyForeignKey

from councilmatic_core.models import (
    Bill,
    Event,
    Post,
    Person,
    Organization,
    EventManager,
    Membership as CoreMembership,
)

from lametro.models.cms import DeletedEventDisplaySettings
from lametro.utils import (
    format_full_text,
    parse_subject,
    timed_get,
    LAMetroRequestTimeoutException,
)
from councilmatic.settings_jurisdiction import (
    BILL_STATUS_DESCRIPTIONS,
    MEMBER_BIOS,
    TEST_BODIES,
)

app_timezone = pytz.timezone(settings.TIME_ZONE)
logger = logging.getLogger(__name__)


class SourcesMixin(object):
    @property
    def web_source(self):
        try:
            return self.sources.get(note="web")
        except ObjectDoesNotExist:
            return None

    @property
    def api_source(self):
        try:
            return self.sources.get(note="api")
        except ObjectDoesNotExist:
            return None


class LAMetroBillManager(models.Manager):
    def get_queryset(self):
        """
        The Councilmatic database contains both "private" and "public" bills.
        This issue thread explains why:
        https://github.com/datamade/la-metro-councilmatic/issues/345#issuecomment-455683240

        We do not display "private" bills in Councilmatic.
        Metro staff devised three checks for knowing when to hide or show a report:

        (1) Is the bill private (i.e., `restrict_view` is True)? Then, do not show it.
        N.b., the scrapers contain logic for populating the restrict_view field.

        (2) Does the Bill have a classification of "Board Box" or "Board
        Correspondence"? Then, show it.

        (3) Is the Bill on a published agenda, i.e., an event with the
        status of "passed" or "cancelled"? Then, show it.

        (4) Sometimes motions are made during meetings that were not submitted
        in advance, i.e., they do not appear on the published agenda. They will
        be entered as matter history, which we translate to bill actions. Does
        the bill have any associated actions? Then, show it.
        https://github.com/datamade/la-metro-councilmatic/issues/477

        NOTE! A single bill can appear on multiple event agendas. We thus call
        'distinct' on the below query, otherwise the queryset would contain
        duplicate bills.

        WARNING! Be sure to use LAMetroBill, rather than the base Bill class,
        when getting bill querysets. Otherwise restricted view bills
        may slip through the crevices of Councilmatic display logic.
        """
        qs = super().get_queryset()

        # Should we return test bills?
        if not settings.SHOW_TEST_OBJECTS:
            test_obj_filter = ~Q(extras__matter_body_name__in=TEST_BODIES) | Q(
                extras__matter_body_name__isnull=True
            )
            qs = qs.filter(test_obj_filter)

        on_published_agenda = Q(
            eventrelatedentity__agenda_item__event__status="passed"
        ) | Q(eventrelatedentity__agenda_item__event__status="cancelled")
        is_board_box = Q(board_box=True)
        has_minutes_history = Q(actions__isnull=False) & Q(
            extras__local_classification="Motion / Motion Response"
        )

        qs = (
            qs.exclude(extras__restrict_view=True)
            .annotate(
                board_box=Case(
                    When(
                        extras__local_classification__in=(
                            "Board Box",
                            "Board Correspondence",
                        ),
                        then=True,
                    ),
                    When(classification__contains=["Board Box"], then=True),
                    When(classification__contains=["Board Correspondence"], then=True),
                    default=False,
                    output_field=models.BooleanField(),
                )
            )
            .filter(on_published_agenda | is_board_box | has_minutes_history)
            .distinct()
        )

        return qs

    def with_event_action_description(self, event):
        """
        Annotate each bill with the action description for the given event.
        """

        date = datetime.strptime(event.start_date[:10], "%Y-%m-%d").date()
        org = event.participants.filter(entity_type="organization").values(
            "organization_id"
        )[:1]

        action = BillAction.objects.filter(
            bill=OuterRef("pk"),
            organization_id=Subquery(org),
            date=date,
        ).order_by("-order")

        return self.annotate(
            event_action_description=Subquery(action.values("description")[:1])
        )


class LAMetroBill(Bill, SourcesMixin):
    objects = LAMetroBillManager()

    class Meta:
        proxy = True

    # LA METRO CUSTOMIZATION
    @property
    def friendly_name(self):
        full_text = self.extras.get("plain_text")

        results = None

        if full_text:
            results = format_full_text(full_text)

        if results:
            title = parse_subject(results)
        else:
            title = self.bill_type

        return "{0} - {1}".format(self.identifier, title.upper())

    def _status(self, description):
        if description and description.upper() in BILL_STATUS_DESCRIPTIONS.keys():
            return BILL_STATUS_DESCRIPTIONS[description.upper()]["search_term"]
        return None

    # LA METRO CUSTOMIZATION
    @property
    def inferred_status(self):
        """
        Infer the status of a bill for tagging on Bill Detail and Search views.

        Depends on how many different meetings the bill shows up in, see:
        https://github.com/Metro-Records/la-metro-councilmatic/issues/1278#issuecomment-3549489723
        """

        # Find the latest action and action description
        latest = self.current_action
        if not latest:
            return ""
        status = self._status(latest.description)

        # Get all actions and agenda to find all involved organizations
        aa = self.actions_and_agendas
        unique_orgs = {a["organization"] for a in aa if "organization" in a}

        if len(unique_orgs) > 1:

            # Get the latest action per organization and drop "withdrawn" orgs
            latest_statuses = {}
            for org in unique_orgs:
                for a in reversed(aa):
                    if a.get("organization") == org:
                        org_status = self._status(a["description"])
                        print(org_status)
                        if not org_status or org_status in ["Withdrawn", "None"]:
                            break
                        else:
                            latest_statuses[org] = org_status
                            break

            # After dropping withdrawn, if only one org left, use that status
            if len(latest_statuses) == 1:
                for remaining_status in latest_statuses.values():
                    return remaining_status
            # If there are still multiple orgs, and one is the board, use its latest action
            else:
                board_org = Organization.objects.get(name="Board of Directors")
                if board_org in unique_orgs:
                    # If board agenda approved, return status from the Board Meeting
                    try:
                        LAMetroEvent.objects.get(
                            participants__entity_type="organization",
                            participants__organization=board_org.id,
                            start_time__date=latest.date,
                            extras__approved_minutes=True,
                        )
                        return latest_statuses[board_org]

                    # If board agenda not approved, fall through
                    except LAMetroEvent.DoesNotExist:
                        pass

                # If board is not one of the orgs, only Active tag allowed
                return status if status == "Active" else ""

        # Only one org involved ever just return latest status
        return status

    # LA METRO CUSTOMIZATION
    @property
    def attachments(self):
        return self.documents.all()

    @property
    def controlling_body(self):
        return self.from_organization

    @property
    def topics(self):
        return sorted(self.subject)

    @property
    def rich_topics(self):
        return LAMetroSubject.objects.filter(name__in=self.subject).order_by("name")

    @property
    def board_report(self):
        try:
            br = self.versions.get(note="Board Report")
            br.url = br.links.get().url
        except BillVersion.DoesNotExist:
            br = None

        return br

    @property
    def actions_and_agendas(self):
        """
        Return list of dictionaries, each representing an action or an agenda on
        which the given bill appears, in the format:

        {
            'date': <datetime>,
            'description': <str>,
            'event': <LAMetroEvent>,
            'organization': <Organization>
        }
        """
        actions = self.actions.all()
        events = LAMetroEvent.objects.filter(agenda__related_entities__bill=self)

        data = []

        for action in actions:
            try:
                event = LAMetroEvent.objects.get(
                    participants__entity_type="organization",
                    participants__organization=action.organization,
                    start_time__date=action.date,
                )
            except LAMetroEvent.DoesNotExist:
                logger.warning(
                    "Could not find event corresponding to action on Board "
                    + "Report {0} by {1} on {2}".format(
                        self.identifier, action.organization, action.date
                    )
                )
                continue

            action_dict = {
                "date": action.date_dt,
                "description": action.description,
                "event": event,
                "organization": action.organization,
            }

            data.append(action_dict)

        for event in events:
            try:
                # Attempt to return Metro org object.
                org = LAMetroOrganization.objects.get(
                    id=event.participants.first().organization_id
                )
            except LAMetroOrganization.DoesNotExist:
                # If a corresponding org does not exist, e.g., in the case of
                # appearing on the agenda of a public hearing, return the event
                # participant object.
                org = event.participants.first()

            event_dict = {
                "date": event.start_time.date(),
                "description": "SCHEDULED",  # Use a description of "SCHEDULED"
                "event": event,
                "organization": org,
            }

            data.append(event_dict)

        # Sort actions by date, and list SCHEDULED actions before other actions on that date
        # SCHEDULED descriptions are kept uppercase to use ascii-betical sorting
        sorted_data = sorted(
            data,
            key=lambda x: (
                x["date"],
                (
                    x["description"].upper()
                    if x["description"] == "SCHEDULED"
                    else x["description"].lower()
                ),
            ),
        )

        return sorted_data


class RelatedBillManager(models.Manager):
    def get_queryset(self):
        qs = super().get_queryset()
        return qs.exclude(related_bill__extras__restrict_view=True)


class RelatedBill(RelatedBill):
    class Meta:
        proxy = True

    objects = RelatedBillManager()

    bill = ProxyForeignKey(
        LAMetroBill, related_name="related_bills", on_delete=models.CASCADE
    )

    related_bill = ProxyForeignKey(
        LAMetroBill,
        related_name="related_bills_reverse",
        null=True,
        on_delete=models.SET_NULL,
    )


class LAMetroPost(Post):
    class Meta:
        proxy = True

    def get_feature(self, membership=None):
        if membership:
            council_member = membership.person.name
            detail_link = membership.person.slug

        else:
            council_member = "Vacant"
            detail_link = ""

        return {
            "type": "Feature",
            "geometry": json.loads(self.shape.json),
            "properties": {
                "district": self.label,
                "council_member": council_member,
                "detail_link": "/person/" + detail_link,
                "select_id": "polygon-{}".format(slugify(self.label)),
            },
        }

    @property
    def acting_label(self):
        if self.extras.get("acting"):
            return "Acting " + self.label
        else:
            return self.label

    @property
    def geographic_features(self):
        current_memberships = self.memberships.filter(
            start_date_dt__lte=Now(), end_date_dt__gt=Now()
        ) or [None]

        yield from (self.get_feature(membership) for membership in current_memberships)


class LAMetroPerson(Person, SourcesMixin):
    class Meta:
        proxy = True

    @property
    def slug_name(self):
        return slugify(self.name)

    @property
    def link_html(self):
        return "<a href='{}'>{}</a>".format(
            reverse("lametro:person", args=[self.slug]), self.name
        )

    @property
    def latest_council_membership(self):
        filter_kwarg = {
            "organization__name": settings.OCD_CITY_COUNCIL_NAME,
        }
        city_council_memberships = self.memberships.filter(**filter_kwarg)

        # Select posts denoting membership, i.e., exclude leadership
        # posts, like 1st Chair.
        # See: https://github.com/opencivicdata/python-opencivicdata/issues/129
        #
        # N.b., the CEO is not *technically* a member of the board, but their
        # role is on the membership side of the membership/leadership dichotomy.
        # See: https://github.com/datamade/la-metro-councilmatic/issues/351
        primary_memberships = city_council_memberships.filter(
            Q(role="Chief Executive Officer")
            | Q(role="Board Member")
            | Q(role="Nonvoting Board Member")
        )

        if primary_memberships.exists():
            return primary_memberships.order_by("-end_date").first()
        return None

    @property
    def latest_committee_membership(self):
        return (
            self.memberships.exclude(organization__name=settings.OCD_CITY_COUNCIL_NAME)
            .order_by("-end_date")
            .first()
        )

    @property
    def current_committee_seat(self):
        m = self.latest_committee_membership
        if m and m.end_date_dt > timezone.now():
            return m

        return None

    @property
    def current_district(self):
        m = self.latest_council_membership
        if m and m.post:
            return m.post.label
        return ""

    @property
    def board_office(self):
        office_roles = (
            "Chair",
            "1st Chair",
            "Vice Chair",
            "1st Vice Chair",
            "2nd Chair",
            "2nd Vice Chair",
        )

        try:
            office_membership = self.current_memberships.get(
                organization__name=settings.OCD_CITY_COUNCIL_NAME, role__in=office_roles
            )
        except Membership.DoesNotExist:
            office_membership = None

        return office_membership

    @cached_property
    def committee_sponsorships(self):
        """
        This property returns a list of five bills, which have recent actions
        from the organizations that the person has memberships in.

        Organizations do not include the Board of Directors.
        """
        qs = (
            LAMetroBill.objects.defer("extras")
            .filter(
                actions__organization__classification="committee",
                actions__organization__memberships__in=self.current_memberships,
            )
            .order_by("-actions__date")
            .distinct()[:5]
        )

        return qs

    @classmethod
    def ceo(cls):
        try:
            ceo = Membership.objects.get(
                post__role="Chief Executive Officer",
                start_date_dt__lte=Now(),
                end_date_dt__gt=Now(),
            ).person
        except Membership.DoesNotExist:
            ceo = None

        return ceo

    @property
    def current_bio(self):
        if self.councilmatic_biography:
            bio = self.councilmatic_biography

        elif self.slug_name in MEMBER_BIOS:
            bio = MEMBER_BIOS[self.slug_name]

        else:
            return False

        return bio

    @property
    def current_memberships(self):
        return self.memberships.filter(start_date_dt__lte=Now(), end_date_dt__gt=Now())


class LAMetroEventManager(EventManager):
    def get_queryset(self):
        """
        NOTE: Be sure to use LAMetroEvent, rather than the base Event class,
        when getting event querysets. If a test event or deleted event slips
        through, it is likely because we used the default Event to get the
        queryset.

        """

        qs = super().get_queryset().exclude(location__name__icontains="test")

        # hide deleted events, but allow overridden events to show
        override = DeletedEventDisplaySettings.deleted_events.through.objects.values(
            "lametroevent_id"
        )

        deleted = (
            super()
            .get_queryset()
            .filter(extras__deleted_in_legistar=True)
            .exclude(pk__in=override)
        )

        qs = qs.exclude(id__in=deleted)

        return qs

    def including_test_and_deleted_events(self):
        return super().get_queryset()

    def with_media(self):
        """
        This function proves useful in the EventDetailView
        and EventsView (which returns all Events – often, filtered and sorted).

        We prefetch EventMedia (i.e., 'media_urls') in these views:
        this makes for a more efficient page load.
        We also order the 'media_urls' by label, ensuring that links to SAP audio
        come after links to English audio. 'mediaqueryset' facilitates
        the ordering of prefetched 'media_urls'.
        """
        mediaqueryset = EventMedia.objects.annotate(
            olabel=Case(
                When(note__endswith="(SAP)", then=Value(0)),
                output_field=models.CharField(),
            )
        ).order_by("-olabel")

        return self.prefetch_related(
            Prefetch("media", queryset=mediaqueryset)
        ).prefetch_related("media__links")


class LiveMediaMixin(object):
    BASE_MEDIA_URL = "http://metro.granicus.com/mediaplayer.php?"
    GENERIC_ENGLISH_MEDIA_URL = BASE_MEDIA_URL + "camera_id=3"
    GENERIC_SPANISH_MEDIA_URL = BASE_MEDIA_URL + "camera_id=2"

    @property
    def bilingual(self):
        """
        Upstream, when an English-language event can be paired with a Spanish-
        language event, the GUID of the Spanish-language event is added to the
        extras dictionary, e.g., return True if the sap_guid is present, else
        return False.
        """
        return bool(self.extras.get("sap_guid"))

    def _valid(self, media_url):
        try:
            response = timed_get(media_url)
        except (LAMetroRequestTimeoutException, requests.RequestException):
            return False

        if (
            response.ok
            and "The event you selected is not currently in progress"
            not in response.text
        ):
            return True
        else:
            return False

    @property
    def english_live_media_url(self):
        if self.slug in settings.COUNCILMATIC_SUPPRESS_LIVE_MEDIA:
            return None

        guid = self.extras["guid"]
        english_url = self.BASE_MEDIA_URL + "event_id={guid}".format(guid=guid)

        if self._valid(english_url):
            return english_url
        else:
            return self.GENERIC_ENGLISH_MEDIA_URL

    @property
    def spanish_live_media_url(self):
        if self.slug in settings.COUNCILMATIC_SUPPRESS_LIVE_MEDIA:
            return None

        """
        If there is not an associated Spanish event, there will not be
        Spanish audio for the event, e.g., return None.
        """
        if self.bilingual:
            guid = self.extras["sap_guid"]
            spanish_url = self.BASE_MEDIA_URL + "event_id={guid}".format(guid=guid)

            if self._valid(spanish_url):
                return spanish_url
            else:
                return self.GENERIC_SPANISH_MEDIA_URL

        else:
            return None


class LAMetroEvent(Event, LiveMediaMixin, SourcesMixin):
    GENERIC_ECOMMENT_URL = "https://metro.granicusideas.com/meetings?scope=past"

    UPCOMING_ECOMMENT_MESSAGE = (
        "Online public comment will be available on this page once the meeting "
        "begins."
    )

    PASSED_ECOMMENT_MESSAGE = "Online public comment for this meeting has closed."

    """
    Fun fact: The longest Metro meeting on record is 5.38 hours
    long (see issue #251). Hence, when looking for "current" meeting,
    we check for meetings scheduled to begin up to six hours ago.
    """

    CURRENT_MEETING_WINDOW_IN_HOURS = 6

    objects = LAMetroEventManager()

    class Meta:
        proxy = True

    @classmethod
    def most_recent_past_meetings(cls):
        """
        Returns meetings that have occured in the past two weeks.

        Don't check with has_passed cached property because some past
        meetings may not have had a live broadcast (see issue #1296)
        """

        two_weeks_ago = timezone.now() - timedelta(weeks=2)
        meetings_in_past_two_weeks = (
            cls.objects.with_media()
            .filter(start_time__gte=two_weeks_ago)
            .filter(start_time__lte=timezone.now())
            .order_by("-start_time")
            .exclude(status="cancelled")
        )

        return meetings_in_past_two_weeks

    @classmethod
    def upcoming_board_meetings(cls):
        """
        In rare instances, there are two board meetings in a given month, e.g.,
        one regular meeting and one special meeting. Display both on the
        homepage by returning all upcoming board meetings scheduled for the
        month of the next upcoming meeting.
        """
        board_meetings = (
            cls.objects.select_related("location")
            .filter(name__icontains="Board Meeting", start_time__gt=timezone.now())
            .order_by("start_time")
        )

        if board_meetings.exists():
            next_meeting = board_meetings.first()

            return board_meetings.filter(
                start_time__month=next_meeting.start_time.month,
                start_time__year=next_meeting.start_time.year,
            ).order_by("start_time")

        return cls.objects.none()

    @staticmethod
    def _time_ago(**kwargs):
        """
        Convenience method for returning localized, negative timedeltas.
        """
        return timezone.now() - relativedelta(**kwargs)

    @staticmethod
    def _time_from_now(**kwargs):
        """
        Convenience method for returning localized, positive timedeltas.
        """
        return timezone.now() + relativedelta(**kwargs)

    @classmethod
    def _potentially_current_meetings(cls):
        """
        Used to determine whether to check Granicus for streaming meetings.
        """
        current_window_start = cls._time_ago(hours=cls.CURRENT_MEETING_WINDOW_IN_HOURS)
        five_minutes_from_now = cls._time_from_now(minutes=5)

        was_cancelled = Q(status="cancelled")
        has_passed = Q(broadcast__observed=True) & ~Q(
            pk__in=cls._streaming_meeting().values_list("pk")
        )

        return (
            cls.objects.including_test_and_deleted_events()
            .prefetch_related("broadcast")
            .filter(
                start_time__gte=current_window_start,
                start_time__lte=five_minutes_from_now,
            )
            .exclude(was_cancelled | has_passed)
        )

    @classmethod
    def _streaming_meeting(cls):
        """
        Granicus provides a running events endpoint that returns an array of
        GUIDs for streaming meetings. Metro events occur one at a time, but two
        GUIDs appear when an event is live: one for the English audio, and one
        for the Spanish audio.

        Hit the endpoint, and return the corresponding meeting, or an empty
        queryset.
        """
        running_events = cache.get("running_events")
        if running_events is None:
            try:
                running_events = timed_get(
                    "https://metro.granicus.com/running_events.php"
                )

            except (LAMetroRequestTimeoutException, requests.RequestException) as e:
                logger.warning(e)
                # Cache an empty Response if Granicus request fails
                running_events = requests.Response()
                return cls.objects.none()

            finally:
                # Cache running events for one minute
                cache.set("running_events", running_events, 60)

        if running_events.status_code == 200:
            for guid in running_events.json():
                # We get back two GUIDs, but we won't know which is the English
                # audio GUID stored in the 'guid' field of the extras dict. Thus,
                # we iterate.
                #
                # Note that our stored GUIDs are all uppercase, because they come
                # that way from the Legistar API. The running events endpoint
                # returns all-lowercase GUIDs, so we need to uppercase them for
                # comparison.
                meeting = cls.objects.filter(extras__guid=guid.upper())

                if meeting:
                    return meeting

        return cls.objects.none()

    @classmethod
    def current_meeting(cls):
        """
        If there is a meeting scheduled to begin in the last six hours or in
        the next five minutes, hit the running events endpoint.

        If there is a running event, return the corresponding meeting.

        If there are no running events, return meetings scheduled to begin in
        the last 20 minutes (to account for late starts) or in the next five
        minutes (to show meetings as current, five minutes ahead of time).

        Otherwise, return an empty queryset.
        """
        scheduled_meetings = cls._potentially_current_meetings()

        if scheduled_meetings:
            streaming_meeting = cls._streaming_meeting()

            if streaming_meeting:
                current_meetings = streaming_meeting

            else:
                # Sometimes, streams start later than a meeting's start time.
                # Check for meetings scheduled to begin in the last 20 minutes
                # so they are returned as current in the event that the stream
                # does not start on time.
                #
                # Note that 'scheduled_meetings' already contains meetings
                # scheduled to start in the last six hours or in the next five
                # minutes, so we just need to add the 20-minute lower bound to
                # return meetings scheduled in the last 20 minutes or in the
                # next five minutes.
                twenty_minutes_ago = cls._time_ago(minutes=20)

                # '.annotate' adds a boolean field, 'is_board_meeting'. We want
                # to show board meetings first, so order in reverse, since False
                # (0) comes before True (1).
                current_meetings = (
                    scheduled_meetings.filter(start_time__gte=twenty_minutes_ago)
                    .annotate(
                        is_board_meeting=RawSQL(
                            "opencivicdata_event.name like %s", ("%Board Meeting%",)
                        )
                    )
                    .order_by("-is_board_meeting")
                )

        else:
            current_meetings = cls.objects.none()
            manually_live = LAMetroEvent.objects.filter(
                broadcast__is_manually_live=True
            )

            if manually_live.count() != 0:
                current_meetings = manually_live

        return current_meetings

    @classmethod
    def upcoming_committee_meetings(cls):
        """
        Show a minimum of five meetings, up to and including the next board
        meeting.

        NOTE: This property name is a misnomer, inherited from django-councilmatic.
        """
        # Sometimes there are meetings scheduled for the same time as the
        # board meeting. Show the board meeting last.
        meetings = (
            cls.objects.filter(start_time__gt=timezone.now())
            .select_related("location")
            .annotate(
                is_board_meeting=RawSQL(
                    "opencivicdata_event.name like %s", ("%Board Meeting%",)
                )
            )
            .order_by("start_time", "is_board_meeting")
        )

        if not cls.upcoming_board_meetings().exists():
            return meetings[:5]

        date_of_next_board_meeting = cls.upcoming_board_meetings().last().start_time

        if meetings.filter(start_time__lte=date_of_next_board_meeting).count() >= 5:
            return meetings.filter(start_time__lte=date_of_next_board_meeting)

        else:
            return meetings[:5]

    @property
    def is_upcoming(self):
        """
        An event is upcoming starting at 5 p.m. local time the evening before
        its start time and ending once the meeting begins.
        """
        local_now = app_timezone.localize(datetime.now())

        day_before = (self.start_time - timedelta(days=1)).date()

        local_evening_before = app_timezone.localize(
            datetime(day_before.year, day_before.month, day_before.day, 17, 0)
        )

        return (
            self.status != "cancelled"
            and local_now >= local_evening_before
            and not any([self.is_ongoing, self.has_passed])
        )

    @property
    def is_ongoing(self):
        return self in type(self)._streaming_meeting() or self.has_manual_broadcast

    @cached_property
    def has_passed(self):
        if self.broadcast.exists():
            try:
                return self.broadcast.get().observed and not self.is_ongoing
            except EventBroadcast.MultipleObjectsReturned:
                # Account for there being a regular broadcast and a manual broadcast at once
                broadcasts = self.broadcast.filter(is_manually_live=False).count()
                if broadcasts == 1:
                    return self.broadcast.first().observed and not self.is_ongoing

        return False

    @property
    def ecomment_url(self):
        if self.extras.get("ecomment"):
            return self.extras["ecomment"]

        elif self.is_ongoing:
            return self.GENERIC_ECOMMENT_URL

    @property
    def ecomment_message(self):
        if self.status == "cancelled":
            return

        elif self.has_passed:
            return self.PASSED_ECOMMENT_MESSAGE

        else:
            return self.UPCOMING_ECOMMENT_MESSAGE

    @property
    def accepts_public_comment(self):
        meetings_without_public_comment = {
            "Special Board Budget Workshop",
        }

        return self.name not in meetings_without_public_comment

    @property
    def accepts_live_comment(self):
        meetings_without_live_comment = {
            "Measure R Independent Taxpayer Oversight Committee",
            "Measure M Independent Taxpayer Oversight Committee",
            "Independent Citizen’s Advisory and Oversight Committee",
        }

        return self.name not in meetings_without_live_comment

    @classmethod
    def todays_meetings(cls):
        today_la = app_timezone.localize(datetime.now()).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        today_utc = today_la.astimezone(pytz.utc)
        tomorrow_utc = today_utc + timedelta(days=1)

        return cls.objects.filter(
            start_time__gte=today_utc, start_time__lt=tomorrow_utc
        ).prefetch_related("broadcast", "location")

    @property
    def display_status(self):
        if self.status == "cancelled":
            return "Cancelled"
        elif self.has_passed:
            return "Concluded"
        elif self.is_ongoing:
            return "In progress"
        else:
            return "Upcoming"

    @property
    def has_manual_broadcast(self):
        return self.broadcast.filter(is_manually_live=True).exists()

    @property
    def event_page_url(self):
        link = reverse("lametro:event", args=(self.slug,))
        return link


class EventBroadcast(models.Model):
    """
    Record of whether we've seen a meeting broadcast.
    """

    event = models.ForeignKey(
        LAMetroEvent, related_name="broadcast", on_delete=models.CASCADE
    )

    observed = models.BooleanField(default=True)
    is_manually_live = models.BooleanField(default=False)


class EventAgendaItem(EventAgendaItem):
    class Meta:
        proxy = True

    event = ProxyForeignKey(
        LAMetroEvent, related_name="agenda", on_delete=models.CASCADE
    )


class EventRelatedEntity(EventRelatedEntity):
    class Meta:
        proxy = True

    agenda_item = ProxyForeignKey(
        EventAgendaItem, related_name="related_entities", on_delete=models.CASCADE
    )

    bill = ProxyForeignKey(LAMetroBill, null=True, on_delete=models.SET_NULL)


class LAMetroOrganization(Organization, SourcesMixin):
    """
    Overrides use the LAMetroEvent object, rather than the default Event
    object, so test events are hidden appropriately.
    """

    class Meta:
        proxy = True

    @property
    def link_html(self):
        link_fmt = '<a href="{0}">{1}</a>'

        if self.classification == "committee":
            link_path = reverse("lametro:committee", args=(self.slug,))
            return link_fmt.format(link_path, self.name)

        if self.classification == "legislature":
            link_path = reverse("lametro:council_members")
            return link_fmt.format(link_path, self.name)

        return self.name

    @property
    def recent_events(self):
        events = LAMetroEvent.objects.filter(participants__organization=self)
        events = events.order_by("-start_time")
        return events

    @property
    def upcoming_events(self):
        """
        grabs events in the future
        """
        events = (
            LAMetroEvent.objects.filter(
                participants__entity_type="organization",
                participants__entity_name=self.name,
            )
            .filter(start_time__gt=datetime.now(app_timezone))
            .order_by("start_time")
            .all()
        )
        return events

    @property
    def all_members(self):
        return self.memberships.filter(start_date_dt__lte=Now(), end_date_dt__gt=Now())

    @property
    def chairs(self):
        if hasattr(settings, "COMMITTEE_CHAIR_TITLE"):
            chairs = self.memberships.filter(
                role=settings.COMMITTEE_CHAIR_TITLE,
                start_date_dt__lte=Now(),
                end_date_dt__gt=Now(),
            ).select_related("person__councilmatic_person")

            #            for chair in chairs:
            #                chair.person = chair.person.councilmatic_person

            return chairs
        else:
            return []

    @classmethod
    def committees_with_current_members(cls):
        ceo = LAMetroPerson.ceo()
        current_memberships = Membership.objects.exclude(person=ceo).filter(
            start_date_dt__lte=Now(),
            end_date_dt__gt=Now(),
            organization__classification="committee",
        )
        return (
            cls.objects.filter(classification="committee")
            .filter(memberships__in=current_memberships)
            .distinct()
        )


class Membership(CoreMembership):
    class Meta:
        proxy = True

    organization = ProxyForeignKey(
        LAMetroOrganization,
        related_name="memberships",
        # memberships will go away if the org does
        on_delete=models.CASCADE,
        help_text="A link to the Organization in which the Person is a member.",
    )

    person = ProxyForeignKey(
        LAMetroPerson,
        related_name="memberships",
        null=True,
        # Membership will just unlink if the person goes away
        on_delete=models.SET_NULL,
        help_text="A link to the Person that is a member of the Organization.",
    )

    post = ProxyForeignKey(
        LAMetroPost,
        related_name="memberships",
        null=True,
        # Membership will just unlink if the post goes away
        on_delete=models.SET_NULL,
        help_text="The Post held by the member in the Organization.",
    )


class Packet(models.Model):
    class Meta:
        abstract = True

    updated_at = models.DateTimeField(auto_now=True)
    url = models.URLField()
    ready = models.BooleanField(default=False)

    @property
    def related_entity(self):
        raise NotImplementedError()

    @property
    def related_files(self):
        raise NotImplementedError()

    def save(self, *args, merge=True, **kwargs):
        if merge:
            self._merge_docs()

        # MERGE_HOST contains a trailing slash
        self.url = "{host}{slug}.pdf".format(
            host=settings.MERGE_HOST, slug=self.related_entity.slug
        )

        super().save(*args, **kwargs)

    def is_ready(self):
        if not self.ready:
            response = requests.head(self.url)
            if response.status_code == 200:
                self.ready = True
                super().save()

        return self.ready

    def _merge_docs(self):
        data = {
            "run_id": "merge_{0}_{1}".format(
                self.related_entity.slug, datetime.now().isoformat()
            ),
            "conf": {
                "identifier": self.related_entity.slug,
                "attachment_links": self.related_files,
            },
            "replace_microseconds": "false",
        }

        requests.post(settings.MERGE_ENDPOINT, json=data)


class BillPacket(Packet):
    bill = models.OneToOneField(
        LAMetroBill, related_name="packet", on_delete=models.CASCADE
    )

    @property
    def related_entity(self):
        return self.bill

    @property
    def related_files(self):
        board_report = self.bill.versions.get()

        attachments = self.bill.documents.annotate(
            index=Case(
                When(note__istartswith="0", then=Value("z")),
                default=F("note"),
                output_field=models.CharField(),
            )
        ).order_by("index")

        doc_links = [board_report.links.get().url]

        # sometimes there is more than one url for the same document name
        # https://metro.legistar.com/LegislationDetail.aspx?ID=3104422&GUID=C30D3376-7265-477B-AFFA-815270400538%3e%5d%3e
        # I'm not sure if this a data problem or not, so we'll just
        # add all the doc links
        doc_links += [link.url for doc in attachments for link in doc.links.all()]

        return doc_links


class EventPacket(Packet):
    event = models.OneToOneField(
        LAMetroEvent, related_name="packet", on_delete=models.CASCADE
    )

    @property
    def related_entity(self):
        return self.event

    @property
    def related_files(self):
        agenda_doc = self.event.documents.get(note="Agenda")

        related = [agenda_doc.links.get().url]

        agenda_items = (
            self.event.agenda.filter(related_entities__bill__documents__isnull=False)
            .annotate(int_order=Cast("order", models.IntegerField()))
            .order_by("int_order")
            .distinct()
        )

        for item in agenda_items:
            for entity in item.related_entities.filter(bill__isnull=False):
                try:
                    related_bill = entity.bill
                except LAMetroBill.DoesNotExist:
                    # We configure event agenda items to return LAMetroBill
                    # objects. Sometimes, agenda items concern bills that do
                    # not meet criteria for display, e.g., the bill is private
                    # or it does not appear on a published agenda. (See the
                    # LAMetroBill manager for an exhaustive list of display
                    # criteria.) In this case, trying to access the bill via
                    # the event agenda item will raise this exception. Skip
                    # adding those documents to the event packet.
                    continue
                else:
                    bill_packet = BillPacket(bill=related_bill)
                    related.extend(bill_packet.related_files)

        return related


class LAMetroSubject(models.Model):
    CLASSIFICATION_CHOICES = [
        ("bill_type_exact", "Board Report Type"),
        ("lines_and_ways_exact", "Lines / Ways"),
        ("phase_exact", "Phase"),
        ("project_exact", "Project"),
        ("metro_location_exact", "Metro Location"),
        ("geo_admin_location_exact", "Geographic / Administrative Location"),
        ("significant_date_exact", "Significant Date"),
        ("motion_by_exact", "Motion By"),
        ("topics_exact", "Subject"),
        ("plan_program_policy_exact", "Plan, Program, or Policy"),
    ]

    class Meta:
        unique_together = ["guid", "name"]

    name = models.CharField(max_length=256, unique=True)
    guid = models.CharField(max_length=256, blank=True, null=True)
    classification = models.CharField(
        max_length=256, default="topics_exact", choices=CLASSIFICATION_CHOICES
    )
    bills = models.ManyToManyField("LAMetroBill", related_name="subjects")

    def __str__(self):
        if self.guid is not None:
            return "{0} ({1})".format(self.name, self.guid)

        else:
            return self.name


class TranslationNotification(models.Model):
    """
    Tracks notifications sent to the Translation Suite
    """

    ENTITY_CHOICES = [("bill", "bill"), ("event", "event")]
    STATUS_CHOICES = [
        ("waiting", "waiting"),
        ("delivered", "delivered"),
        ("failed", "failed"),
    ]

    entity_type = models.CharField(choices=ENTITY_CHOICES, max_length=32)
    status = models.CharField(choices=STATUS_CHOICES, default="waiting", max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)
    bill = models.ForeignKey(
        LAMetroBill,
        null=True,
        blank=True,
        related_name="notifications",
        on_delete=models.CASCADE,
    )
    event = models.ForeignKey(
        LAMetroEvent,
        null=True,
        blank=True,
        related_name="notifications",
        on_delete=models.CASCADE,
    )
    data = models.JSONField(
        help_text="The entity's data that will be sent to the translation suite"
    )

    class Meta:
        constraints = [
            # Ensure only one of the related entity types is assigned
            models.CheckConstraint(
                condition=(Q(bill__isnull=False) & Q(event__isnull=True))
                | (Q(bill__isnull=True) & Q(event__isnull=False)),
                name="only_one_entity",
            )
        ]
