#!/usr/bin/env python
# Licensed under a 3-clause BSD style license - see LICENSE.rst
"""
Tests for pyvo.dal.query
"""
import warnings
from functools import partial

from contextlib import ExitStack
from io import BytesIO
from os import listdir

import pytest
import requests
import requests_mock

import numpy as np

import platform

from pyvo.dal.query import DALService, DALQuery, DALResults, Record, Upload
from pyvo.dal.exceptions import (DALServiceError, DALQueryError, DALFormatError,
                                 DALOverflowWarning, DALRateLimitError)
from pyvo.version import version

from astropy.table import Table, QTable
from astropy.io.votable import parse as votableparse
from astropy.io.votable.tree import VOTableFile

try:
    # Workaround astropy deprecation, remove try/except once >=6.0 is required
    from astropy.io.votable.tree import TableElement
except ImportError:
    from astropy.io.votable.tree import Table as TableElement

from astropy.io.fits import HDUList
from astropy.utils.data import get_pkg_data_contents, get_pkg_data_filename

get_pkg_data_contents = partial(
    get_pkg_data_contents, package=__package__, encoding='binary')

VOTABLE_ERROR_DOC = b"""<?xml version="1.0" encoding="utf-8"?>
<VOTABLE version="1.4" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">
 <RESOURCE type="results">
  <INFO name="QUERY_STATUS" value="ERROR">Field UPLOAD: Syntax error in UPLOAD parameter (near 3)</INFO>
 </RESOURCE>
</VOTABLE>"""


@pytest.fixture()
def register_mocks(mocker):
    with ExitStack() as stack:
        matchers = [
            stack.enter_context(mocker.register_uri(
                'GET', '//example.com/query/basic',
                content=get_pkg_data_contents('data/query/basic.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/missingtable',
                content=get_pkg_data_contents('data/query/missingtable.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/missingresource',
                content=get_pkg_data_contents('data/query/missingresource.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/missingcolumns',
                content=get_pkg_data_contents('data/query/missingcolumns.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/firstresource',
                content=get_pkg_data_contents('data/query/firstresource.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/rootinfo',
                content=get_pkg_data_contents('data/query/rootinfo.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/tableinfo',
                content=get_pkg_data_contents('data/query/tableinfo.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/dataset',
                content=get_pkg_data_contents('data/query/dataset.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/querydata/image.fits',
                content=get_pkg_data_contents('data/querydata/image.fits')
            )),
            # mocker.register_uri(
            #     'GET', 'http://example.com/querydata/votable.xml',
            #     content=get_pkg_data_contents('data/querydata/votable.xml')
            # ),
            # mocker.register_uri(
            #     'GET', 'http://example.com/querydata/votable-datalink.xml',
            #     content=get_pkg_data_contents('data/querydata/votable-datalink.xml')
            # ),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/nonexistant',
                text='Not Found', status_code=404
            )),
            stack.enter_context(mocker.register_uri(
                'GET', '//example.com/query/errornous',
                text='Error', status_code=500
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/plaintext_error',
                content=b'No intersection between cutout and image',
                headers={'Content-Type': 'text/plain; charset=utf-8'},
                status_code=500
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/errorstatus',
                content=get_pkg_data_contents('data/query/errorstatus.xml')
            )),
            stack.enter_context(mocker.register_uri(
                'GET', 'http://example.com/query/overflowstatus',
                content=get_pkg_data_contents('data/query/overflowstatus.xml')
            )),
        ]

        def verbosetest_callback(request, context):
            assert 'VERBOSE' in request.qs and '1' in request.qs['VERBOSE']
            return get_pkg_data_contents('data/query/basic.xml')

        matchers.append(stack.enter_context(mocker.register_uri(
            'GET', 'http://example.com/query/verbosetest',
            content=verbosetest_callback
        )))

        def useragent_callback(request, context):
            assert 'User-Agent' in request.headers
            assert request.headers['User-Agent'] == 'pyvo-unittest pyVO/{} Python/{} ({}) (IVOA-test)'.format(
                version, platform.python_version(), platform.system())
            return get_pkg_data_contents('data/query/basic.xml')

        matchers.append(stack.enter_context(mocker.register_uri(
            'GET', 'http://example.com/query/useragent',
            content=useragent_callback
        )))

        yield matchers


def _test_results(results):
    """Regression test result columns for correctnes"""
    assert len(results) == 3

    assert results['1', 0] == 23
    assert results['1', 1] == 42
    assert results['1', 2] == 1337

    truth = 'Illuminatus'
    assert results['2', 0] == truth
    truth = "Don't panic, and always carry a towel"
    assert results['2', 1] == truth
    truth = 'Elite'
    assert results['2', 2] == truth


def _test_records(records):
    """ Regression test dal records for correctness"""
    assert len(records) == 3

    assert all([isinstance(record, Record) for record in records])

    assert records[0]['1'] == 23

    truth = 'Illuminatus'
    assert records[0]['2'] == truth

    assert records[1]['1'] == 42
    truth = "Don't panic, and always carry a towel"
    assert records[1]['2'] == truth

    assert records[2]['1'] == 1337
    truth = 'Elite'
    assert records[2]['2'] == truth


@pytest.fixture
def url():
    return "http://example.com/query/basic"


@pytest.fixture
def description():
    return "An example service."


@pytest.fixture
def basic_service(url, description):
    return DALService(url, capability_description=description)


@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
@pytest.mark.usefixtures('register_mocks')
class TestDALService:

    def test_init(self, url, description, basic_service):
        """Test if baseurl and description are passed correctly"""
        assert basic_service.baseurl == url
        assert basic_service.capability_description == "An example service."

    def test__repr__(self, basic_service):
        assert str(basic_service) == (f"DALService(baseurl : '{basic_service.baseurl}',"
                                      f" description : '{basic_service.capability_description}')")

    def test_search(self):
        """
        Test (in conjunction with mocker) that parameters arrive serverside,
        while also ensuring data consistency
        """
        service = DALService('http://example.com/query/verbosetest')
        dalresults = service.search(VERBOSE=1)

        _test_results(dalresults)
        _test_records(dalresults)

    def test_useragent(self):
        service = DALService('http://example.com/query/useragent')
        service.search()

    def test_http_exception_404(self):
        service = DALService('http://example.com/query/nonexistant')

        try:
            service.search()
        except DALServiceError as exc:
            assert exc.code == 404
        else:
            assert False

    def test_http_exception_500(self):
        service = DALService('http://example.com/query/errornous')

        try:
            service.search()
        except DALServiceError as exc:
            assert exc.code == 500
        else:
            assert False

    def test_http_exception_message_preserved(self):
        query = DALQuery('http://example.com/query/plaintext_error')
        stream = query.execute_stream()
        stream.read()
        with pytest.raises(DALServiceError) as exc_info:
            query.raise_if_error()
        assert 'No intersection between cutout and image' in str(exc_info.value)

    def test_error_body_readable(self):
        query = DALQuery('http://example.com/query/plaintext_error')
        stream = query.execute_stream()
        assert stream.read() == b'No intersection between cutout and image'

    def test_sync_votable_error_raises_query_error(self):
        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/query/votable_error',
                   content=VOTABLE_ERROR_DOC, status_code=500,
                   headers={'Content-Type': 'application/x-votable+xml'})
            with pytest.raises(DALQueryError, match="Syntax error in UPLOAD"):
                DALService('http://example.com/query/votable_error').search()

    def test_query_exception(self):
        service = DALService('http://example.com/query/errorstatus')

        with pytest.raises(DALQueryError):
            service.search()

    def test_query_warning(self):
        service = DALService('http://example.com/query/overflowstatus')

        with pytest.warns(DALOverflowWarning):
            service.search()

    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W53")
    def test_format_exception(self):
        with pytest.raises(DALFormatError):
            service = DALService('http://example.com/query/missingtable')
            service.search()

        with pytest.raises(DALFormatError):
            service = DALService('http://example.com/query/missingresource')
            service.search()

        with pytest.raises(DALFormatError):
            service = DALService('http://example.com/query/missingcolumns')
            service.search()


@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
@pytest.mark.usefixtures('register_mocks')
class TestDALQuery:
    def test_url(self):
        queries = (
            DALQuery('http://example.com/query/basic'),
            DALQuery(b'http://example.com/query/basic'),
        )

        assert all(
            q.queryurl == 'http://example.com/query/basic' for q in queries
        )

    def test_params(self):
        query = DALQuery(
            'http://example.com/query/basic', verbose=1, foo='BAR')

        assert query['VERBOSE'] == 1
        assert query['FOO'] == 'BAR'

    def test_execute(self):
        query = DALQuery('http://example.com/query/basic')
        dalresults = query.execute()

        assert dalresults.queryurl == 'http://example.com/query/basic'

        _test_results(dalresults)
        _test_records(dalresults)

    def test_execute_raw(self):
        query = DALQuery('http://example.com/query/basic')
        raw = query.execute_raw()

        assert raw.startswith(b'<?xml')
        assert raw.strip().endswith(b'</VOTABLE>')

    def test_execute_stream_clears_stale_ex_on_success(self, mocker):
        query = DALQuery('http://example.com/query/basic')
        with mocker.register_uri('GET', '//example.com/query/basic',
                                 text='Server Error', status_code=500):
            query.execute_stream()
        assert query._ex is not None

        with mocker.register_uri('GET', '//example.com/query/basic',
                                 content=get_pkg_data_contents('data/query/basic.xml')):
            query.execute_stream()
        assert query._ex is None

    def test_execute_votable_raises_parse_error_not_stale_http_error(self, mocker):
        query = DALQuery('http://example.com/query/basic')
        with mocker.register_uri('GET', '//example.com/query/basic',
                                 text='Server Error', status_code=500):
            query.execute_stream()
        assert query._ex is not None

        with mocker.register_uri('GET', '//example.com/query/basic',
                                 content=b'not valid votable xml',
                                 status_code=200):
            with pytest.raises(DALFormatError):
                query.execute_votable()


@pytest.mark.filterwarnings('ignore::astropy.io.votable.exceptions.W03')
@pytest.mark.filterwarnings('ignore::astropy.io.votable.exceptions.W06')
@pytest.mark.usefixtures('register_mocks')
class TestDALResults:
    def test_init(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        assert dalresults.queryurl == 'http://example.com/query/basic'
        assert isinstance(dalresults.votable, VOTableFile)
        assert isinstance(dalresults.resultstable, TableElement)

        assert dalresults.fieldnames == ('1', '2')
        assert (
            dalresults.fielddescs[0].name, dalresults.fielddescs[1].name
        ) == ('1', '2')

        assert dalresults.status == ('OK', 'OK')

    def test_from_result_url(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')
        assert dalresults.status == ('OK', 'OK')

    def test_init_errorstatus(self):
        with pytest.raises(DALQueryError):
            DALResults.from_result_url('http://example.com/query/errorstatus')

    def test_init_overflowstatus(self):
        with pytest.warns(DALOverflowWarning):
            DALResults.from_result_url('http://example.com/query/overflowstatus')

    def test_init_missingtable(self):
        with pytest.raises(DALFormatError):
            DALResults.from_result_url('http://example.com/query/missingtable')

    @pytest.mark.filterwarnings('ignore::astropy.io.votable.exceptions.W53')
    def test_init_missingresource(self):
        with pytest.raises(DALFormatError):
            DALResults.from_result_url(
                'http://example.com/query/missingresource')

    def test_from_result_url_http_error(self):
        url = 'http://example.com/query/plaintext_error'
        with pytest.raises(DALServiceError) as exc_info:
            DALResults.from_result_url(url)
        assert exc_info.value.code == 500
        assert str(exc_info.value) == f'No intersection between cutout and image for {url}'

    @pytest.mark.parametrize("exc", [requests.ConnectionError, requests.Timeout])
    def test_from_result_url_network_error(self, mocker, exc):
        url = 'http://example.com/query/unreachable'
        with mocker.register_uri('GET', url, exc=exc):
            with pytest.raises(DALServiceError) as exc_info:
                DALResults.from_result_url(url)
        assert isinstance(exc_info.value.cause, exc)
        assert exc_info.value.code == 0

    def test_init_missingcolumns(self):
        with pytest.raises(DALFormatError):
            DALResults.from_result_url(
                'http://example.com/query/missingcolumns')

    def test_init_firstresource(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/firstresource')
        assert dalresults.status == ('OK', 'OK')

    def test_init_tableinfo(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/tableinfo')
        assert dalresults.status == ('OK', 'OK')

    def test_init_rootinfo(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/rootinfo')
        assert dalresults.status == ('OK', 'OK')

    def test_repr(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        assert repr(dalresults)[0:26] == "<DALResultsTable length=3>"

    def test_iter(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        records = list(iter(dalresults))

        _test_results(dalresults)
        _test_records(records)

    def test_dataconsistency(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        assert isinstance(dalresults['1'], np.ndarray)
        assert isinstance(dalresults['2'], np.ndarray)

        _test_results(dalresults)
        _test_records(dalresults)

    def test_table_conversion(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        assert isinstance(dalresults.to_table(), Table)
        assert isinstance(dalresults.to_qtable(), QTable)
        assert len(dalresults) == len(dalresults.to_table())
        assert len(dalresults) == len(dalresults.to_qtable())

    def test_id_over_name(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        assert isinstance(dalresults['_1'], np.ndarray)
        assert isinstance(dalresults['_2'], np.ndarray)

        table = dalresults.to_table()
        with pytest.raises(KeyError):
            assert table['_1']
        with pytest.raises(KeyError):
            assert table['_2']

    def test_nosuchcolumn(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        with pytest.raises(KeyError):
            dalresults['nosuchcolumn']

        with pytest.raises(KeyError):
            dalresults.getdesc('nosuchcolumn')

    def test_columnaliases(self):
        dalresults = DALResults.from_result_url(
            'http://example.com/query/basic')

        assert dalresults.fieldname_with_ucd('foo') == '1'
        assert dalresults.fieldname_with_ucd('bar') == '1'

        assert dalresults.fieldname_with_utype('foobar') == '2'

        assert dalresults.fieldname_with_ucd('baz') is None
        assert dalresults.fieldname_with_utype('foobaz') is None

    def test_check_overflow_warning_no_maxrec(self):
        with pytest.warns(DALOverflowWarning):
            dalresults = DALResults.from_result_url('http://example.com/query/overflowstatus')

        with pytest.warns(DALOverflowWarning, match="Results truncated due to server limits"):
            dalresults.check_overflow_warning()

    def test_check_overflow_warning_exact_match(self):
        with pytest.warns(DALOverflowWarning):
            dalresults = DALResults.from_result_url('http://example.com/query/overflowstatus')

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            dalresults.check_overflow_warning(client_set_maxrec=3)

    def test_check_overflow_warning_service_truncation(self):
        with pytest.warns(DALOverflowWarning):
            dalresults = DALResults.from_result_url('http://example.com/query/overflowstatus')

        with pytest.warns(DALOverflowWarning, match="Results truncated at 3 records by service limits"):
            dalresults.check_overflow_warning(client_set_maxrec=1000)

    def test_check_overflow_warning_uses_stored_maxrec(self):
        with pytest.warns(DALOverflowWarning):
            dalresults = DALResults.from_result_url('http://example.com/query/overflowstatus')

        dalresults._client_set_maxrec = 1000

        with pytest.warns(DALOverflowWarning, match="Results truncated at 3 records by service limits"):
            dalresults.check_overflow_warning()

    def test_check_overflow_warning_parameter_overrides_stored(self):
        with pytest.warns(DALOverflowWarning):
            dalresults = DALResults.from_result_url('http://example.com/query/overflowstatus')

        dalresults._client_set_maxrec = 1000

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            dalresults.check_overflow_warning(client_set_maxrec=3)

    def test_check_overflow_warning_no_overflow_status(self):
        dalresults = DALResults.from_result_url('http://example.com/query/basic')

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            dalresults.check_overflow_warning(client_set_maxrec=1000)

    def test_handle_overflow_warning_default_behavior(self):
        votable = votableparse(BytesIO(get_pkg_data_contents('data/query/overflowstatus.xml')))

        with pytest.warns(DALOverflowWarning,
                          match="Result set limited by user- or server-supplied MAXREC parameter."):
            _ = DALResults(votable, url='http://test.com')

    def test_stored_client_set_maxrec_initialization(self):
        votable = votableparse(BytesIO(get_pkg_data_contents('data/query/basic.xml')))

        result = DALResults(votable, url='http://test.com', client_set_maxrec=100)
        assert result._client_set_maxrec == 100

        result2 = DALResults(votable, url='http://test.com')
        assert result2._client_set_maxrec is None


@pytest.mark.filterwarnings('ignore::astropy.io.votable.exceptions.W03')
@pytest.mark.filterwarnings('ignore::astropy.io.votable.exceptions.W06')
@pytest.mark.usefixtures('register_mocks')
class TestRecord:
    def test_itemaccess(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]

        assert record['1'] == 23
        truth = 'Illuminatus'
        assert record['2'] == truth

        assert record['_1'] == 23
        assert record['_2'] == truth

    def test_nosuchcolumn(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]

        with pytest.raises(KeyError):
            record['nosuchcolumn']

    def test_iter(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]

        record = list(iter(record))

        assert record[0] == '1'
        assert record[1] == '2'

    def test_len(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]

        assert len(record) == 2

    def test_repr(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]
        truth = 'Illuminatus'
        assert repr(record) == repr(('23', truth))

    def test_get(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]

        assert record.get('2', decode=True) == 'Illuminatus'

    def test_columnaliases(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]

        assert record.getbyucd('foo') == 23
        assert record.getbyucd('bar') == 23

        truth = 'Illuminatus'
        assert record.getbyutype('foobar') == truth

        assert record.getbyucd('baz') is None
        assert record.getbyutype('foobaz') is None

    def test_datasets(self):
        records = DALResults.from_result_url(
            'http://example.com/query/dataset')

        record = records[0]
        assert record.getdataurl() == 'http://example.com/querydata/image.fits'
        dataset = record.getdataset()
        HDUList.fromstring(dataset.read())

    def test_nodataset(self):
        record = DALResults.from_result_url(
            'http://example.com/query/basic')[0]

        assert record.getdataurl() is None

        with pytest.raises(KeyError):
            record.getdataset().read()

    def test_cachedataset(self, tmpdir):
        tmpdir = str(tmpdir)

        record = DALResults.from_result_url(
            'http://example.com/query/dataset')[0]

        record.cachedataset(dir=tmpdir)

        assert "dataset.dat" in listdir(tmpdir)


class TestUpload:
    bytesio = BytesIO(get_pkg_data_contents('data/query/dataset.xml', encoding='binary'))
    filename = get_pkg_data_filename('data/query/dataset.xml')
    astropy_table = Table.read(filename)
    records = DALResults(votableparse(filename))

    @pytest.mark.parametrize('content', (bytesio, filename, astropy_table, records))
    def test_upload(self, content):
        upload = Upload('up', content)

        fileobj = upload.fileobj()

        assert fileobj

        fileobj.close()

    def test_upload_nonfileobj(self):
        upload = Upload('up', 'some text that is not a resource')

        with pytest.raises(ValueError):
            upload.fileobj()


def _http_error(content, content_type, status_code=500):
    response = requests.models.Response()
    response.status_code = status_code
    response.headers['Content-Type'] = content_type
    response._content = content
    return requests.exceptions.HTTPError(
        f"{status_code} Server Error", response=response)


class TestFromExcept:
    URL = 'http://example.com/tap/async'

    @pytest.mark.parametrize("content_type", [
        "application/x-votable+xml", "text/xml;content=x-votable"])
    def test_votable_message(self, content_type):
        exc = DALServiceError.from_except(
            _http_error(VOTABLE_ERROR_DOC, content_type), self.URL)
        assert exc.code == 500
        assert str(exc) == (
            "Field UPLOAD: Syntax error in UPLOAD parameter (near 3)"
            f" for {self.URL}")

    @pytest.mark.parametrize("content", [
        b"<html><body>Oops</body></html>",
        b"<VOTABLE version='1.4'><RESOURCE type='results'>"
        b"<INFO name='QUERY_STATUS' value='OK'/></RESOURCE></VOTABLE>",
        b"<VOTABLE version='1.4'><RESOURCE type='results'>"
        b"<INFO value='ERROR'>no name</INFO></RESOURCE></VOTABLE>",
    ])
    def test_unusable_xml_falls_back(self, content):
        exc = DALServiceError.from_except(
            _http_error(content, "text/xml"), self.URL)
        assert exc.code == 500
        assert str(exc) == "500 Server Error"

    def test_other_info_before_error(self):
        content = (
            b"<VOTABLE version='1.4'><RESOURCE type='results'>"
            b"<INFO value='x'>Something else</INFO>"
            b"<INFO name='QUERY_STATUS' value='ERROR'>error</INFO>"
            b"</RESOURCE></VOTABLE>")
        exc = DALServiceError.from_except(
            _http_error(content, "text/xml"), self.URL)
        assert str(exc) == f"error for {self.URL}"

    def test_json_message(self):
        exc = DALServiceError.from_except(
            _http_error(b'{"detail": "Bad request"}', "application/json", 400), self.URL)
        assert exc.code == 400
        assert str(exc) == f'{{"detail": "Bad request"}} for {self.URL}'

    def test_rate_limit_message(self):
        exc = DALServiceError.from_except(
            _http_error(VOTABLE_ERROR_DOC, "application/x-votable+xml", 429), self.URL)
        assert isinstance(exc, DALRateLimitError)
        assert str(exc) == (
            "Field UPLOAD: Syntax error in UPLOAD parameter (near 3)"
            f" for {self.URL}")

    def test_unreadable_body_falls_back(self, monkeypatch):
        def broken_text(self):
            raise requests.exceptions.ChunkedEncodingError("Connection broken")

        monkeypatch.setattr(requests.models.Response, 'text', property(broken_text))
        exc = DALServiceError.from_except(_http_error(b'', 'text/plain'), self.URL)
        assert exc.code == 500
        assert str(exc) == "500 Server Error"
