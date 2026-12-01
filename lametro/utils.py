import csv
import datetime
import os
import re
import pytz
import requests
import sys
import time
import logging

from django.conf import settings

from haystack.utils.highlighting import Highlighter

app_timezone = pytz.timezone(settings.TIME_ZONE)
logger = logging.getLogger(__name__)


def to_datetime(date, local=False):
    dt = datetime.datetime(date.year, date.month, date.day)

    if local:
        return pytz.timezone(settings.TIME_ZONE).localize(dt)

    return dt


class ExactHighlighter(Highlighter):
    """
    This class customizes the Haystack Highlighter to allow for
    highlighting multi-word strings.
    https://django-haystack.readthedocs.io/en/master/highlighting.html#highlighter
    https://github.com/django-haystack/django-haystack/blob/master/haystack/utils/highlighting.py

    Use this class to build custom filters in `search_result.html`.
    """

    def __init__(self, query, **kwargs):
        super(Highlighter, self).__init__()
        self.query_words = self.make_query_words(query)

    def make_query_words(self, query):
        query_words = set()
        if query.startswith('"') and query.endswith('"'):
            query_words.add(query.strip('"'))
        else:
            query_words = set(
                [
                    word.lower()
                    for word in query.split()
                    if not word.startswith("-") and len(word) > 3
                ]
            )

        return query_words


def format_full_text(full_text):
    """
    The search results and board report titles (on the BillDetail) should show
    the "SUBJECT:" header from the board report when present. The ocr_full_text
    contains this information. Some example snippets:

    # Subject header followed by two linebreaks.
    ..Subject\nSUBJECT:\tFOOD SERVICE OPERATOR\n\n..Action\nACTION:\tAWARD
    SERVICES CONTRACT\n\n..

    # Subject header followed by a return carriage and linebreak.
    ..Subject/Action\r\nSUBJECT: MONTHLY REPORT ON CRENSHAW/LAX SAFETY\r\nACTION:
    RECEIVE AND FILE\r\n

    # Subject header with a linebreak in the middle and without an ACTION header.
    ..Subject\nSUBJECT:    REVISED MOTION BY DIRECTORS HAHN, SOLIS, \nGARCIA,
    AND DUPONT-WALKER\n..Title\n
    """
    results = ""

    if full_text:
        clean_full_text = (
            full_text.replace("\n\n", "NEWLINE")
            .replace("\r\n", "NEWLINE")
            .replace("\n..", "NEWLINE")
            .replace("\n", " ")
        )
        match = re.search("(SUBJECT:)(.*?)(NEWLINE|ACTION:)", clean_full_text)
        if match:
            results = match.group(2)

    return results


def parse_subject(text):
    if (
        ("[PROJECT OR SERVICE NAME]" not in text)
        and ("[DESCRIPTION]" not in text)
        and ("[CONTRACT NUMBER]" not in text)
    ):
        return text.strip()


def get_identifier(obj_or_string):
    if isinstance(obj_or_string, str):
        return obj_or_string
    return obj_or_string.id


def get_list_from_csv(filename):
    file_directory = os.path.dirname(__file__)
    absolute_file_directory = os.path.abspath(file_directory)
    my_file = os.path.join(absolute_file_directory, "..", "data", filename)

    with open(my_file) as f:
        reader = csv.DictReader(f)

        new_fieldnames = []
        for field in reader.fieldnames:
            new_fieldname = field.lower().replace(" ", "_")
            new_fieldnames.append(new_fieldname)
        reader.fieldnames = new_fieldnames

        my_list = [row for row in reader]

    return my_list


class LAMetroRequestTimeoutException(Exception):
    def __init__(self, url, timeout):
        super().__init__(f"Request to {url} took longer than {timeout} seconds.")


def timed_get(url, params=None, **kwargs):
    """
    Convenience function to ensure GET requests that time out raise an exception.

    See https://stackoverflow.com/a/71453648
    """

    # Pass the timeout through to requests as well: the trace function below
    # can't interrupt a socket that's blocked waiting for data.
    kwargs.setdefault("timeout", settings.REQUEST_TIMEOUT)
    TOTAL_TIMEOUT = kwargs["timeout"]

    def trace_function(frame, event, arg):
        """
        Makes sure our request raises an exception if the total time from
        start to finish exceeds TOTAL_TIMEOUT.
        """
        if time.time() - start > TOTAL_TIMEOUT:
            raise LAMetroRequestTimeoutException(url, TOTAL_TIMEOUT)

        return trace_function

    start = time.time()
    sys.settrace(trace_function)
    try:
        resp = requests.get(url, params, **kwargs)
    except Exception as e:
        raise e
    finally:
        sys.settrace(None)

    return resp


def check_translations(document_id, entity_type):
    """
    Checks translation suite for alternate files to display on this app
    """
    api_url = f"https://{settings.TRANSLATION_SUITE_URL}/api/document-files/"
    data = {
        "api_key": settings.TRANSLATION_API_KEY,
        "document_id": document_id,
        "entity_type": entity_type,
    }

    try:
        response: requests.Response = timed_get(api_url, params=data, timeout=5)
        response.raise_for_status()
    except (
        LAMetroRequestTimeoutException,
        requests.Timeout,
        requests.ConnectionError,
    ):
        logger.warning(f"Request to {api_url} timed out.")
        return None
    except requests.HTTPError:
        logger.warning(
            f"Request to {api_url} resulted in non-200 status code: {response.status_code}"
        )
        return None
    else:
        return response.json()
