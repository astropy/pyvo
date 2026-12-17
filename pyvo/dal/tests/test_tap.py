# Licensed under a 3-clause BSD style license - see LICENSE.rst
"""
Tests for pyvo.dal.tap
"""
import warnings
from copy import deepcopy
from functools import partial
from contextlib import ExitStack
import datetime
import re
from io import BytesIO, StringIO
from unittest.mock import Mock
from urllib.parse import parse_qsl
import tempfile

import pytest
import requests
import requests_mock

from pyvo import dal
from pyvo.dal.tap import escape, search, AsyncTAPJob, TAPService
from pyvo.dal import (
    DALQueryError, DALServiceError, DALOverflowWarning, DALRateLimitError,
    DALJobTimeoutError)
from pyvo.io.uws import JobFile
from pyvo.io.uws.tree import Parameter, Result, ErrorSummary, Message
from pyvo.auth.authsession import AuthSession
from pyvo.io.vosi.exceptions import VOSIError
from pyvo.utils import prototype
from pyvo.io.vosi.tapregext import TimeLimits, TableAccess

from astropy.time import Time, TimeDelta

from astropy.utils.data import get_pkg_data_contents

get_pkg_data_contents = partial(
    get_pkg_data_contents, package=__package__, encoding='binary')

job_re_path_full = re.compile('^http://example.com/tap/async/([0-9]+)')
job_re_path = re.compile('^/tap/async/([0-9]+)')

job_re_phase_full = re.compile('^http://example.com/tap/async/([0-9]+)/phase')

job_re_parameters_full = re.compile(
    '^http://example.com/tap/async/([0-9]+)/parameters')

job_re_result_full = re.compile(
    '^http://example.com/tap/async/([0-9]+)/results/result')


def _test_image_results(results):
    assert len(results) == 10


@pytest.fixture()
def sync_fixture(mocker):
    def callback(request, context):
        return get_pkg_data_contents('data/tap/obscore-image.xml')

    with mocker.register_uri(
        'POST', 'http://example.com/tap/sync', content=callback
    ) as matcher:
        yield matcher


@pytest.fixture()
def create_fixture(mocker):
    def match_request(request):
        data = request.text.read()
        if b'VOSITable' in data:
            assert request.headers['Content-Type'] == 'text/xml', 'Wrong file format'
        elif b'VOTable' in data:
            assert request.headers['Content-Type'] == \
                'application/x-votable+xml', 'Wrong file format'
        else:
            assert False, 'BUG'
        return True

    with mocker.register_uri(
        'PUT', 'https://example.com/tap/tables/abc',
        additional_matcher=match_request, status_code=201
    ) as matcher:
        yield matcher


@pytest.fixture()
def delete_fixture(mocker):
    with mocker.register_uri(
        'DELETE', 'https://example.com/tap/tables/abc', status_code=200,
    ) as matcher:
        yield matcher


@pytest.fixture()
def load_fixture(mocker):
    def match_request(request):
        data = request.text.read()
        if b',' in data:
            assert request.headers['Content-Type'] == 'text/csv', 'Wrong file format'
        elif b'\t' in data:
            assert request.headers['Content-Type'] == \
                'text/tab-separated-values', 'Wrong file format'
        elif b'FITSTable' in data:
            assert request.headers['Content-Type'] == \
                'application/fits', 'Wrong file format'
        else:
            assert False, 'BUG'
        return True

    with mocker.register_uri(
        'POST', 'https://example.com/tap/load/abc',
        additional_matcher=match_request, status_code=200,
    ) as matcher:
        yield matcher


def get_index_job(phase):
    return """<?xml version="1.0" encoding="UTF-8"?>
    <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
    xmlns:xlink="http://www.w3.org/1999/xlink" version="1.1">
        <uws:jobId>v3njuz4k1ebpdb5q</uws:jobId>
        <uws:runId />
        <uws:ownerId>user</uws:ownerId>
        <uws:phase>{}</uws:phase>
        <uws:quote>2021-10-29T17:34:19.638</uws:quote>
        <uws:creationTime>2021-10-28T17:34:19.638</uws:creationTime>
        <uws:startTime xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true" />
        <uws:endTime xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true" />
        <uws:executionDuration>14400</uws:executionDuration>
        <uws:destruction>2021-11-04T17:34:19.638</uws:destruction>
        <uws:parameters>
            <uws:parameter id="index">article</uws:parameter>
            <uws:parameter id="table">cadcauthtest1.pyvoTestTable</uws:parameter>
            <uws:parameter id="unique">true</uws:parameter>
        </uws:parameters>
        <uws:results />
    </uws:job>""".format(phase).encode('utf-8')


@pytest.fixture()
def overflow_fixture(mocker):
    """Mock TAP service that returns overflow status with exactly 10 records"""
    def callback(request, context):
        votable_content = '''<?xml version="1.0" encoding="UTF-8"?>
<VOTABLE version="1.3" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">
  <RESOURCE type="results">
    <INFO name="QUERY_STATUS" value="OVERFLOW">Result truncated due to MAXREC</INFO>
    <TABLE>
      <FIELD name="id" datatype="int"/>
      <FIELD name="value" datatype="char" arraysize="*"/>
      <DATA>
        <TABLEDATA>''' + ''.join(f'<TR><TD>{i}</TD><TD>test{i}</TD></TR>' for i in range(10)) + '''
        </TABLEDATA>
      </DATA>
    </TABLE>
  </RESOURCE>
</VOTABLE>'''
        return votable_content.encode('utf-8')

    with mocker.register_uri(
        'POST', 'http://example.com/tap/sync', content=callback
    ) as matcher:
        yield matcher


class MockAsyncTAPServer:
    def __init__(self):
        self._jobs = dict()

    def validator(self, request):
        data = dict(parse_qsl(request.body))
        if 'QUERY' in data:
            if "select" not in data['QUERY'].casefold():
                raise DALQueryError("Missing select")

    def use(self, mocker):
        with ExitStack() as stack:
            matchers = {
                'create': stack.enter_context(mocker.register_uri(
                    'POST', 'http://example.com/tap/async',
                    content=self.create
                )),
                'job': stack.enter_context(mocker.register_uri(
                    requests_mock.ANY, job_re_path_full, content=self.job
                )),
                'phase': stack.enter_context(mocker.register_uri(
                    requests_mock.ANY, job_re_phase_full, content=self.phase
                )),
                'parameters': stack.enter_context(mocker.register_uri(
                    requests_mock.ANY, job_re_parameters_full,
                    content=self.parameters
                )),
                'result': stack.enter_context(mocker.register_uri(
                    'GET', job_re_result_full, content=self.result
                )),
                'get_job': stack.enter_context(mocker.register_uri(
                    'GET', 'http://example.com/tap/async/111',
                    content=self.get_job
                )),
                'get_job_list': stack.enter_context(mocker.register_uri(
                    'GET', 'http://example.com/tap/async',
                    content=self.get_job_list
                ))
            }
            yield matchers

    def create(self, request, context):
        if request.method == 'GET':
            return self.get_job_list(request, context)
        self.validator(request)
        newid = max(list(self._jobs.keys()) or [0]) + 1
        data = dict(parse_qsl(request.body))

        job = JobFile()
        job.version = "1.1"
        job.jobid = newid
        if 'test_erroneus_submit.non_existent' in request.text:
            job.phase = 'ERROR'
            job._errorsummary = ErrorSummary()
            job.errorsummary.message = Message()
            job.errorsummary.message.content =\
                'test_erroneus_submit.non_existent not found'
        else:
            job.phase = 'PENDING'
        job.quote = Time.now() + TimeDelta(1, format='sec')
        job.creationtime = Time.now()
        job.executionduration = TimeDelta(3600, format='sec')
        job.destruction = Time.now() + TimeDelta(3600, format='sec')

        for key, value in data.items():
            param = Parameter(id=key)
            param.content = value
            job.parameters.append(param)

        context.status_code = 303
        context.reason = 'See other'
        context.headers['Location'] = (
            f'http://example.com/tap/async/{newid}')

        self._jobs[newid] = job

    def job(self, request, context):
        self.validator(request)
        jobid = int(job_re_path.match(request.path).group(1))

        if request.method == 'GET':
            job = self._jobs[jobid]
            io = BytesIO()
            job.to_xml(io)
            return io.getvalue()
        elif request.method == 'POST':
            data = dict(parse_qsl(request.body))
            action = data.get('ACTION')

            if action == 'DELETE':
                del self._jobs[jobid]

    def phase(self, request, context):
        self.validator(request)
        jobid = int(job_re_path.match(request.path).group(1))

        if request.method == 'GET':
            phase = self._jobs[jobid].phase
            return phase
        elif request.method == 'POST':
            newphase = request.body.split('=')[-1]
            job = self._jobs[jobid]
            result = get_pkg_data_contents('data/tap/obscore-image.xml')

            if newphase == 'RUN':
                newphase = 'COMPLETED'
                result = Result(**{
                    'id': 'result',
                    'size': len(result),
                    'mime-type': 'application/x-votable+xml',
                    'xlink:href': (
                        'http://example.com/tap/async/{}/results/result'
                    ).format(jobid)
                })

                try:
                    job.results[0] = result
                except (IndexError, TypeError):
                    job.results.append(result)

            job.phase = newphase

    def parameters(self, request, context):
        self.validator(request)
        jobid = int(job_re_path.match(request.path).group(1))
        job = self._jobs[jobid]

        if request.method == 'GET':
            pass
        elif request.method == 'POST':
            data = dict(parse_qsl(request.body))

            if 'QUERY' in data:
                assert data['QUERY'] == 'SELECT TOP 42 * FROM ivoa.obsCore'
                for param in job.parameters:
                    if param.id_.lower() == 'query':
                        param.content = data['QUERY']
            if 'UPLOAD' in data:
                for param in job.parameters:
                    if param.id_.lower() == 'upload':
                        uploads1 = {data[0]: data[1] for data in [
                            data.split(',') for data
                            in data['UPLOAD'].split(';')
                        ]}

                        uploads2 = {data[0]: data[1] for data in [
                            data.split(',') for data
                            in param.content.split(';')
                        ]}

                        uploads1.update(uploads2)

                        param.content = ';'.join([
                            f'{key}={value}' for key, value
                            in uploads1.items()
                        ])

    def result(self, request, context):
        self.validator(request)
        return get_pkg_data_contents('data/tap/obscore-image.xml')

    def get_job(self, request, context):
        self.validator(request)
        jobid = int(job_re_path.match(request.path).group(1))

        job = JobFile()
        job.jobid = jobid
        job.phase = 'EXECUTING'
        job.ownerid = '222'
        job.creationtime = Time.now()
        io = BytesIO()
        job.to_xml(io)
        return io.getvalue()

    def _get_jobref_rep(self, jobid, phase, runid, ownerid, creation_time):
        doc = ('    <uws:jobref id="{}">\n'
               '        <uws:phase>{}</uws:phase>\n'
               '        <uws:runId>{}</uws:runId>\n'
               '        <uws:ownerId>{}</uws:ownerId>\n'
               '        <uws:creationTime>{}</uws:creationTime>\n'
               '    </uws:jobref>\n')
        return doc.format(jobid, phase, runid, ownerid, creation_time)

    def get_job_list(self, request, context):
        self.validator(request)
        fields = parse_qsl(request.query)
        phases = []
        last = None
        after = None
        for arg, val in fields:
            if arg == 'PHASE':
                phases.append(val)
            elif arg == 'LAST':
                last = int(val)
            elif arg == 'AFTER':
                after = val

        doc = '<?xml version="1.0" encoding="UTF-8"?>\n' +\
              '<uws:jobs xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0" ' +\
              'xmlns:xlink="http://www.w3.org/1999/xlink" version="1.1">\n'

        if phases:
            doc += self._get_jobref_rep('abc1', 'EXECUTING', 'def1', '21',
                                        '2018-12-20T00:23:15.79')
            doc += self._get_jobref_rep('abc2', 'EXECUTING', 'def2', '21',
                                        '2018-12-20T00:23:15.79')

        if after:
            doc += self._get_jobref_rep('abc3', 'EXECUTING', 'def3', '21',
                                        '2018-12-20T00:23:15.79')

        if last:
            doc += self._get_jobref_rep('abc4', 'EXECUTING', 'def4', '21',
                                        '2018-12-20T00:23:15.79')
            doc += self._get_jobref_rep('abc5', 'EXECUTING', 'def5', '21',
                                        '2018-12-20T00:23:15.79')
            doc += self._get_jobref_rep('abc6', 'EXECUTING', 'def6', '21',
                                        '2018-12-20T00:23:15.79')
        doc += '</uws:jobs>'

        return doc.encode('UTF-8')


@pytest.fixture()
def async_fixture(mocker):
    mock_server = MockAsyncTAPServer()
    yield from mock_server.use(mocker)


@pytest.fixture()
def async_fixture_with_timeout(mocker):
    mock_server = MockAsyncTAPServer()
    yield from mock_server.use(mocker)


def make_tables_fixture(custom_auth=False):
    """
    Returns and registers a pytest fixture to expect tables HTTP calls.

    If custom_auth is true, then an auth header will be expected in all calls.
    """
    kwargs = {}
    if custom_auth:
        kwargs['request_headers'] = {'Authorization': 'Bearer some-token'}

    def fixture(mocker, request):
        def callback_tables(request, context):
            return get_pkg_data_contents('data/tap/tables.xml')

        def callback_table1(request, context):
            return get_pkg_data_contents('data/tap/lazy-table1.xml')

        def callback_table2(request, context):
            return get_pkg_data_contents('data/tap/lazy-table2.xml')

        with ExitStack() as stack:
            matchers = {
                'tables': stack.enter_context(mocker.register_uri(
                    'GET', 'http://example.com/tap/tables', content=callback_tables,
                    **kwargs
                )),
                'table1': stack.enter_context(mocker.register_uri(
                    'GET', 'http://example.com/tap/tables/test.table1',
                    content=callback_table1, **kwargs
                )),
                'table2': stack.enter_context(mocker.register_uri(
                    'GET', 'http://example.com/tap/tables/test.table2',
                    content=callback_table2, **kwargs
                )),
            }

            yield matchers

    return pytest.fixture(fixture)


tables = make_tables_fixture()
"""A fixture to expect tables HTTP requests with no auth."""


tables_custom_auth = make_tables_fixture(custom_auth=True)
"""A fixture to expect tables HTTP requests with auth."""


@pytest.fixture()
def examples(mocker):
    def callback_examplesXHTML(request, context):
        uri = f"://{request.netloc}{request.path}"
        if uri == '://example.com/tap/examples':
            return get_pkg_data_contents('data/tap/examples.htm')
        elif uri == '://example.org/obscore-examples.html':
            return get_pkg_data_contents('data/tap/obscore-examples.html')
        else:
            assert False, f"Unexpected examples URI: {uri}"

    with mocker.register_uri(
        'GET', requests_mock.ANY, content=callback_examplesXHTML
    ) as matcher:
        yield matcher


@pytest.fixture()
def capabilities(mocker):
    def callback(request, context):
        return get_pkg_data_contents('data/tap/capabilities.xml')

    with mocker.register_uri(
        'GET', 'http://example.com/tap/capabilities', content=callback
    ) as matcher:
        yield matcher


@pytest.fixture()
def tapservice(capabilities):
    """
    preferably use this fixture when you need a generic TAP service;
    it saves a bit of parsing overhead.

    (but of course make sure you don't modify it).
    """
    return TAPService('http://example.com/tap')


@pytest.mark.usefixtures('capabilities')
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
@pytest.mark.filterwarnings("error::pyvo.io.vosi.exceptions.W19")
def test_deepcopy_tapservice_with_auth_session():
    """
    deepcopy must not re-run ElementWithXSIType.__init__ on capabilities.

    Without that guard, TAPCapRestriction.__init__ runs with standardID=None
    and raises W19 when capabilities were loaded via AuthSession.
    """
    service = TAPService('http://example.com/tap', session=AuthSession())
    copied = deepcopy(service)

    assert copied is not service
    assert copied.baseurl == service.baseurl
    assert copied.capabilities is not service.capabilities

    orig_tap = service.get_tap_capability()
    copy_tap = copied.get_tap_capability()
    assert copy_tap is not orig_tap
    assert copy_tap.standardid == 'ivo://ivoa.net/std/TAP'
    assert len(copy_tap.languages) == len(orig_tap.languages)
    assert copy_tap.languages[0].name == orig_tap.languages[0].name == 'ADQL'


def test_escape():
    query = 'SELECT * FROM ivoa.obscore WHERE dataproduct_type = {}'
    query = query.format(escape("'image'"))
    assert query == (
        "SELECT * FROM ivoa.obscore WHERE dataproduct_type = ''image''")


@pytest.mark.usefixtures('sync_fixture')
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
def test_search():
    results = search('http://example.com/tap', "SELECT * FROM ivoa.obscore")

    _test_image_results(results)


class TestTAPService:
    def test_init(self):
        url = 'http://example.com/tap'
        description = "An example TAP service."
        service = TAPService(url, capability_description=description)

        assert service.baseurl == url
        assert service.capability_description == description
        assert str(service) == f"""TAPService(baseurl : '{url}', description : '{description}')"""

    def _test_tables(self, vositables):
        assert list(vositables.keys()) == ['test.table1', 'test.table2']

        assert "test.table1" in vositables
        assert "any.random.stuff" not in vositables

        table1, table2 = list(vositables)
        assert table1.description == 'Lazy Test Table 1'
        assert table1.title == 'Test table 1'

        assert table2.description == 'Lazy Test Table 2'
        assert table2.title == 'Test table 2'

    @pytest.mark.usefixtures('tables')
    def test_tables(self):
        service = TAPService('http://example.com/tap')
        self._test_tables(service.tables)

    @pytest.mark.usefixtures('tables_custom_auth')
    def test_tables_custom_auth(self):
        session = requests.Session()
        session.headers = {'Authorization': 'Bearer some-token'}
        service = TAPService('http://example.com/tap', session=session)
        self._test_tables(service.tables)

    def _test_examples(self, parsed_examples):
        assert len(parsed_examples) == 6
        assert "SELECT * FROM rosmaster" in parsed_examples[0]['QUERY']
        # the last query is from the continuation
        assert parsed_examples[-1]['QUERY'].startswith(
            "\nSELECT access_url, t_exptime, t_min FROM ivoa.obscore")

    @pytest.mark.usefixtures('examples')
    def test_examples(self):
        service = TAPService('http://example.com/tap')
        service_examples = service.examples

        self._test_examples(service_examples)

    @pytest.mark.usefixtures('capabilities')
    def test_maxrec(self):
        service = TAPService('http://example.com/tap')

        assert service.maxrec == 20000

    @pytest.mark.usefixtures('capabilities')
    def test_hardlimit(self):
        service = TAPService('http://example.com/tap')

        assert service.hardlimit == 10000000

    @pytest.mark.usefixtures('capabilities')
    def test_get_maxrec_no_mode(self):
        service = TAPService('http://example.com/tap')
        assert service.get_maxrec() == 20000

    @pytest.mark.usefixtures('capabilities')
    def test_get_hardlimit_no_mode(self):
        service = TAPService('http://example.com/tap')
        assert service.get_hardlimit() == 10000000

    @pytest.mark.usefixtures('capabilities')
    def test_upload_methods(self):
        service = TAPService('http://example.com/tap')
        upload_methods = service.upload_methods

        assert upload_methods[0].ivo_id == (
            'ivo://ivoa.net/std/TAPRegExt#upload-https')
        assert upload_methods[1].ivo_id == (
            'ivo://ivoa.net/std/TAPRegExt#upload-ftp')
        assert upload_methods[2].ivo_id == (
            'ivo://ivoa.net/std/TAPRegExt#upload-inline')
        assert upload_methods[3].ivo_id == (
            'ivo://ivoa.net/std/TAPRegExt#upload-http')

    @pytest.mark.parametrize("key, message", [
        ("upload", "use the 'uploads' argument"),
        ("UPLOAD", "use the 'uploads' argument"),
        ("lang", "use the 'language' argument"),
        ("QUERY", "use the 'query' argument"),
        ("request", "set by pyvo and can't be overridden"),
    ])
    def test_reserved_keywords_rejected(self, key, message):
        service = TAPService('http://example.com/tap')
        for method in (service.run_sync, service.run_async,
                       service.submit_job, service.create_query):
            with pytest.raises(TypeError, match=message):
                method("SELECT * FROM TAP_UPLOAD.upl", **{key: {"upl": "x"}})

    @pytest.mark.usefixtures('sync_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_run_sync(self):
        service = TAPService('http://example.com/tap')
        results = service.run_sync("SELECT * FROM ivoa.obscore")
        _test_image_results(results)

    @pytest.mark.usefixtures('sync_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_search(self):
        service = TAPService('http://example.com/tap')
        results = service.search("SELECT * FROM ivoa.obscore")
        _test_image_results(results)

    @pytest.mark.usefixtures('async_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_run_async(self, monkeypatch):
        service = TAPService('http://example.com/tap')
        mock_delete = Mock()
        monkeypatch.setattr(AsyncTAPJob, "delete", mock_delete)
        results = service.run_async("SELECT * FROM ivoa.obscore", delete=False)
        _test_image_results(results)
        # make sure that delete was not called
        mock_delete.assert_not_called()

    @pytest.mark.usefixtures('async_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_run_async_uses_timeout_from_capabilities_when_job_unset(self, monkeypatch):

        service = TAPService('http://example.com/tap')
        orig_create = AsyncTAPJob.create

        def create_without_duration(*args, **kwargs):
            job = orig_create(*args, **kwargs)
            job._job._executionduration = None
            return job

        monkeypatch.setattr(AsyncTAPJob, "create", staticmethod(create_without_duration))
        mock_wait = Mock(return_value=Mock(
            phase='COMPLETED', raise_if_error=Mock(), result=Mock()))
        monkeypatch.setattr(AsyncTAPJob, "wait", mock_wait)

        async_limit = TimeLimits()
        async_limit.for_mode = 'async'
        async_limit._default = 7200

        mock_cap = Mock(spec=TableAccess)
        mock_cap.get_executionduration = Mock(return_value=async_limit)
        monkeypatch.setattr(service, "get_tap_capability", Mock(return_value=mock_cap))

        service.run_async("SELECT * FROM ivoa.obscore", delete=False)
        mock_wait.assert_called_once_with(timeout=7260.0)

    @pytest.mark.usefixtures('async_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_run_async_forwards_explicit_none_timeouts(self, monkeypatch):
        service = TAPService('http://example.com/tap')
        mock_wait = Mock(return_value=Mock(
            phase='COMPLETED', raise_if_error=Mock(), result=Mock()))
        monkeypatch.setattr(AsyncTAPJob, "wait", mock_wait)

        service.run_async(
            "SELECT * FROM ivoa.obscore", delete=False,
            timeout=None, queue_timeout=None)
        mock_wait.assert_called_once_with(timeout=None, queue_timeout=None)

    @pytest.mark.usefixtures('async_fixture')
    def test_run_async_timeout_leaves_job_and_attaches_to_error(self, monkeypatch):
        monkeypatch.setattr('pyvo.dal.tap.sleep', lambda seconds: None)
        service = TAPService('http://example.com/tap')
        mock_delete = Mock()
        monkeypatch.setattr(AsyncTAPJob, "delete", mock_delete)

        orig_create = AsyncTAPJob.create
        created_jobs = []

        def track_create(*args, **kwargs):
            job = orig_create(*args, **kwargs)
            created_jobs.append(job)
            return job

        monkeypatch.setattr(AsyncTAPJob, "create", staticmethod(track_create))

        with requests_mock.Mocker(real_http=False) as rm:
            job_url = 'http://example.com/tap/async/timeout-job'
            rm.post(
                'http://example.com/tap/async',
                status_code=303,
                headers={'Location': job_url})
            rm.post(f'{job_url}/phase', status_code=200)
            rm.get(job_url, [
                {'content': get_index_job("PENDING")},
                {'content': get_index_job("EXECUTING")},
                {'content': get_index_job("EXECUTING")},
            ])

            clock = [0.0]

            def fake_monotonic():
                clock[0] += 0.2
                return clock[0]

            monkeypatch.setattr('pyvo.dal.tap.time.monotonic', fake_monotonic)

            with pytest.raises(DALJobTimeoutError) as excinfo:
                service.run_async(
                    "SELECT * FROM ivoa.obscore", delete=True, timeout=0.1)

        mock_delete.assert_not_called()
        assert excinfo.value.job is created_jobs[0]

        with requests_mock.Mocker() as rm:
            rm.get(excinfo.value.job.url, content=get_index_job("COMPLETED"))
            resumed = excinfo.value.job.wait()
            assert resumed._job.phase == "COMPLETED"

    @pytest.mark.usefixtures('async_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_run_async_on_error(self, monkeypatch):
        service = TAPService('http://example.com/tap')
        mock_delete = Mock()
        monkeypatch.setattr(AsyncTAPJob, "delete", mock_delete)
        with pytest.raises(DALQueryError):
            service.run_async("bad query", delete=True)
            # make sure that the job is deleted even with a bad query
            mock_delete.assert_called_once()

    @pytest.mark.usefixtures('async_fixture')
    def test_submit_job(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")

        assert job.url == 'http://example.com/tap/async/' + job.job_id
        assert job.phase == 'PENDING'
        assert job.execution_duration == TimeDelta(3600, format='sec')
        assert isinstance(job.destruction, Time)
        assert isinstance(job.quote, Time)
        assert job.query == "SELECT * FROM ivoa.obscore"

        job.run()
        job.wait()
        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_erroneus_submit_job(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job(
            "SELECT * FROM test_erroneus_submit.non_existent")
        with pytest.raises(DALQueryError) as e:
            job.raise_if_error()
        assert 'test_erroneus_submit.non_existent not found' in str(e)

    def test_raise_if_error_uses_cached_phase(self, async_fixture):
        matchers = async_fixture
        service = TAPService('http://example.com/tap')
        job = service.submit_job(
            "SELECT * FROM test_erroneus_submit.non_existent")
        call_count_before = matchers["job"].call_count
        with pytest.raises(DALQueryError):
            job.raise_if_error()
        assert call_count_before == matchers["job"].call_count

    @pytest.mark.usefixtures('async_fixture')
    def test_submit_job_case(self):
        """Test using mixed case in the QUERY parameter to a job.

        DALI requires that query parameter names be case-insensitive, and
        some TAP servers reflect the input case into the job record, so the
        TAP client has to be prepared for any case for the QUERY parameter
        name.
        """
        service = TAPService('http://example.com/tap')

        # This has to be tested manually, bypassing the normal client layer,
        # in order to force a mixed-case parameter name.
        response = service._session.post(
            "http://example.com/tap/async",
            data={
                "REQUEST": "doQuery",
                "LANG": "ADQL",
                "quERy": "SELECT * FROM ivoa.obscore",
            }
        )
        response.raw.read = partial(response.raw.read, decode_content=True)
        job = AsyncTAPJob(response.url, session=service._session)

        assert job.url == 'http://example.com/tap/async/' + job.job_id
        assert job.query == "SELECT * FROM ivoa.obscore"

    @pytest.mark.usefixtures('async_fixture')
    def test_modify_job(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job(
            "SELECT * FROM ivoa.obscore", uploads={
                'one': 'http://example.com/uploads/one'
            })
        job.query = "SELECT TOP 42 * FROM ivoa.obsCore"
        job.upload(two='http://example.com/uploads/two')

        for parameter in job._job.parameters:
            if parameter.id_ == 'query':
                assert parameter.content == 'SELECT TOP 42 * FROM ivoa.obsCore'
                break
            elif parameter.id_ == 'upload':
                assert (
                    'one=http://example.com/uploads/one' in parameter.content)
                assert (
                    'two=http://example.com/uploads/two' in parameter.content)

    @pytest.mark.usefixtures('async_fixture')
    def test_get_job(self):
        service = TAPService('http://example.com/tap')
        job = service.get_job('111')
        assert job.jobid == '111'
        assert job.phase == 'EXECUTING'
        assert job.ownerid == '222'

    @pytest.mark.usefixtures('async_fixture')
    @pytest.mark.remote_data
    def test_get_job_list(self):
        service = TAPService('http://example.com/tap')
        # server returns:
        #       - 3 jobs for last atribute
        #       - 2 jobs for phase attribute
        #       - 1 job for after attribute
        # Tests consists in counting the cumulative number of jobs as per
        # above rules
        after = datetime.datetime.now(tz=datetime.timezone.utc)
        assert len(service.get_job_list()) == 0
        assert len(service.get_job_list(last=3)) == 3
        assert len(service.get_job_list(after='2018-04-25T17:46:01Z')) == 1
        assert len(service.get_job_list(phases=['EXECUTING'])) == 2
        assert len(service.get_job_list(after=after,
                                        phases=['EXECUTING'])) == 3
        assert len(service.get_job_list(after='2018-04-25T17:46:01.123Z',
                                        last=3)) == 4
        assert len(service.get_job_list(phases=['EXECUTING'], last=3)) == 5
        assert len(service.get_job_list(phases=['EXECUTING'], last=3,
                                        after=datetime.datetime.now(tz=datetime.timezone.utc))) == 6

    @pytest.mark.usefixtures('create_fixture')
    def test_create_table(self):
        prototype.activate_features('cadc-tb-upload')
        try:
            buffer = BytesIO(b'table definition in VOSITable format')
            service = TAPService('https://example.com/tap')
            service.create_table(name='abc', definition=buffer)
            tmpfile = tempfile.NamedTemporaryFile('w+b', delete=False)
            tmpfile.write(b'table definition in VOTable format here')
            tmpfile.close()
            with open(tmpfile.name, 'rb') as f:
                service.create_table('abc', definition=f, format='VOTable')

            with pytest.raises(ValueError):
                service.create_table('abc', definition=buffer, format='Unknown')
            with pytest.raises(ValueError):
                service.create_table('abc', definition=None, format='VOSITable')
        finally:
            prototype.deactivate_features('cadc-tb-upload')

    @pytest.mark.usefixtures('delete_fixture')
    def test_remove_table(self):
        prototype.activate_features('cadc-tb-upload')
        try:
            service = TAPService('https://example.com/tap')
            service.remove_table(name='abc')
        finally:
            prototype.deactivate_features('cadc-tb-upload')

    @pytest.mark.usefixtures('load_fixture')
    def test_load_table(self):
        # csv content in buffer
        prototype.activate_features('cadc-tb-upload')
        try:
            service = TAPService('https://example.com/tap')
            table_content = BytesIO(b'article,count\nart1,1\nart2,2\nart3,3')
            service.load_table(name='abc', source=table_content, format='csv')

            # tsv content in file
            tmpfile = tempfile.NamedTemporaryFile('w+b', delete=False)
            tmpfile.write(b'article\tcount\nart1\t1\nart2\t2\nart3\t3')
            tmpfile.close()
            with open(tmpfile.name, 'rb') as f:
                service.load_table('abc', source=f, format='tsv')

            # FITSTable content in file
            tmpfile = tempfile.NamedTemporaryFile('w+b', delete=False)
            tmpfile.write(b'FITSTable content here')
            tmpfile.close()
            with open(tmpfile.name, 'rb') as f:
                service.load_table('abc', source=f, format='FITSTable')

            with pytest.raises(ValueError):
                service.load_table('abc', source=table_content, format='Unknown')

            with pytest.raises(ValueError):
                service.load_table('abc', source=None, format='tsv')
        finally:
            prototype.deactivate_features('cadc-tb-upload')

    def test_create_index(self):
        prototype.activate_features('cadc-tb-upload')
        try:
            service = TAPService('https://example.com/tap')

            def match_request_text(request):
                # check details of index are present
                return 'table=abc&index=col1&unique=true' in request.text

            with requests_mock.Mocker() as rm:
                # mock initial post to table-update and the subsequent calls to
                # get, run and check status of the job
                rm.post('https://example.com/tap/table-update',
                        additional_matcher=match_request_text,
                        status_code=303,
                        headers={'Location': 'https://example.com/tap/uws'})
                rm.get('https://example.com/tap/uws',
                       [{'content': get_index_job("PENDING")},
                        {'content': get_index_job("COMPLETED")}])
                rm.post('https://example.com/tap/uws/phase', status_code=200)
                # finally the call
                service.create_index(table_name='abc', column_name='col1',
                                     unique=True)
            # test wrong return status code
                with requests_mock.Mocker() as rm:
                    # mock initial post to table-update and the subsequent calls to
                    # get, run and check status of the job
                    rm.post('https://example.com/tap/table-update',
                            additional_matcher=match_request_text,
                            status_code=200,  # NOT EXPECTED!
                            headers={'Location': 'https://example.com/tap/uws'})
                    with pytest.raises(RuntimeError):
                        service.create_index(table_name='abc', column_name='col1',
                                             unique=True)
        finally:
            prototype.deactivate_features('cadc-tb-upload')

    @pytest.mark.usefixtures('async_fixture')
    def test_job_no_result(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        with pytest.raises(DALServiceError) as excinfo:
            job.fetch_result()

        assert "No result URI available" in str(excinfo.value)
        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_fetch_result_network_error(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()
        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result" xsi:type="vot:VOTable"
                        href="http://example.com/tap/async/1/results/result"/>
                </uws:results>
            </uws:job>'''

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}',
                   text=status_response)
            rm.get(
                f'http://example.com/tap/async/{job.job_id}/results/result',
                exc=requests.exceptions.ConnectTimeout
            )

            with pytest.raises(DALServiceError) as excinfo:
                job.fetch_result()

            assert "Unknown service error" in str(excinfo.value)

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_job_no_result_uri(self):
        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                     xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="diag" xlink:href="uws:executing:10"/>
                </uws:results>
            </uws:job>'''

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}',
                   text=status_response)
            job._update()
            with pytest.raises(DALServiceError) as excinfo:
                job.fetch_result()

            assert "No result URI available" in str(excinfo.value)

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_job_with_empty_error(self):
        error_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                     xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>ERROR</uws:phase>
                <uws:results/>
                <uws:errorSummary>
                    <uws:message></uws:message>
                </uws:errorSummary>
            </uws:job>'''

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}',
                   text=error_response)
            job._update()
            with pytest.raises(DALQueryError) as excinfo:
                job.fetch_result()

            assert "<No useful error from server>" in str(excinfo.value)

    @pytest.mark.usefixtures('async_fixture')
    def test_endpoint_503_with_retry_after(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   status_code=503,
                   headers={'Retry-After': '30'},
                   text='Service temporarily unavailable')

            rm.get('http://example.com/capabilities',
                   status_code=404)

            with pytest.raises(DALServiceError) as excinfo:
                service._get_endpoint('capabilities')

            error_msg = str(excinfo.value)
            assert "503 Service Unavailable (Retry-After: 30)" in error_msg
            assert "404 Not Found" in error_msg

    @pytest.mark.usefixtures('async_fixture')
    def test_endpoint_case_insensitive_retry_after(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   status_code=503,
                   headers={'RETRY-AFTER': '60'},
                   text='Service temporarily unavailable')
            rm.get('http://example.com/capabilities',
                   status_code=404)

            with pytest.raises(DALServiceError) as excinfo:
                service._get_endpoint('capabilities')

            error_msg = str(excinfo.value)
            assert "503 Service Unavailable (Retry-After: 60)" in error_msg

    @pytest.mark.usefixtures('async_fixture')
    def test_endpoint_stops_on_server_error(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            first_url = rm.get('http://example.com/tap/capabilities',
                               status_code=500,
                               text='Internal Server Error')

            second_url = rm.get('http://example.com/capabilities',
                                text='Success')

            with pytest.raises(DALServiceError) as excinfo:
                service._get_endpoint('capabilities')

            assert first_url.call_count == 1
            assert second_url.call_count == 0

            error_msg = str(excinfo.value)
            assert "HTTP Code: 500" in error_msg

    @pytest.mark.usefixtures('async_fixture')
    def test_job_result_with_non_standard_id(self):
        """Test fix for Github issue
        https://github.com/astropy/pyvo/issues/670"""
        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
                <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                    xmlns:xlink="http://www.w3.org/1999/xlink">
                    <uws:jobId>1</uws:jobId>
                    <uws:phase>COMPLETED</uws:phase>
                    <uws:results>
                        <uws:result id="main"
                            xlink:href="http://example.com/tap/async/1/results/result"/>
                    </uws:results>
                </uws:job>'''

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}',
                   text=status_response)
            job._update()

            result = job.result
            assert result is not None
            assert result.id_ == "main"
            assert result.href.endswith("results/result")

    @pytest.mark.usefixtures('async_fixture')
    def test_job_result_fallback_to_id_based_lookup(self):
        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xlink="http://www.w3.org/1999/xlink">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result"
                        xlink:href="http://example.com/tap/async/1/custom/result"/>
                </uws:results>
            </uws:job>'''

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}',
                   text=status_response)
            job._update()
            result = job.result
            assert result is not None
            assert result.id_ == "result"
            assert not result.href.endswith("results/result")

    @pytest.mark.usefixtures('async_fixture')
    def test_job_result_multiple_results(self):
        """Test that standard URL structure is preferred when multiple results exist."""
        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xlink="http://www.w3.org/1999/xlink">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result"
                        xlink:href="http://example.com/tap/async/1/custom/result"/>
                    <uws:result id="main"
                        xlink:href="http://example.com/tap/async/1/results/result"/>
                </uws:results>
            </uws:job>'''

        # Check that we return the /results/result URL if it exists
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}',
                   text=status_response)
            job._update()
            result = job.result
            assert result is not None
            assert result.id_ == "main"
            assert result.href.endswith("results/result")

    @pytest.mark.usefixtures('async_fixture')
    def test_job_result_empty_href(self):
        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xlink="http://www.w3.org/1999/xlink">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result" xlink:href=""/>
                </uws:results>
            </uws:job>'''

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}',
                   text=status_response)
            job._update()
            result = job.result
            assert result is None

    @pytest.mark.usefixtures('async_fixture')
    def test_job_result_handles_attribute_error(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job._job = None
        result = job.result
        assert result is None

    @pytest.mark.usefixtures('async_fixture')
    def test_job_result_handles_malformed_results(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        mock_result = Mock()
        del mock_result.href
        mock_job = Mock()
        mock_job.results = [mock_result]
        job._job = mock_job
        result = job.result
        assert result is None

    @pytest.mark.usefixtures('async_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_fetch_result_retry_connection_error(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()

        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result" xsi:type="vot:VOTable"
                        href="http://example.com/tap/async/1/results/result"/>
                </uws:results>
            </uws:job>'''

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}', text=status_response)

            call_count = 0

            def response_callback(request, context):
                nonlocal call_count
                call_count += 1
                if call_count <= 2:
                    raise requests.exceptions.ConnectionError()
                else:
                    return get_pkg_data_contents('data/tap/obscore-image.xml')

            rm.get(
                f'http://example.com/tap/async/{job.job_id}/results/result',
                content=response_callback
            )

            result = job.fetch_result(max_retries=2)
            assert len(result) == 10
            assert call_count == 3

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
    @pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
    def test_fetch_result_retry_timeout_error(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()

        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result" xsi:type="vot:VOTable"
                        href="http://example.com/tap/async/1/results/result"/>
                </uws:results>
            </uws:job>'''

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}', text=status_response)

            call_count = 0

            def response_callback(request, context):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise requests.exceptions.Timeout()
                else:
                    return get_pkg_data_contents('data/tap/obscore-image.xml')

            rm.get(
                f'http://example.com/tap/async/{job.job_id}/results/result',
                content=response_callback
            )

            result = job.fetch_result(max_retries=1)
            assert len(result) == 10
            assert call_count == 2

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_fetch_result_no_retry_on_http_error(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()

        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result" xsi:type="vot:VOTable"
                        href="http://example.com/tap/async/1/results/result"/>
                </uws:results>
            </uws:job>'''

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}', text=status_response)
            rm.get(
                f'http://example.com/tap/async/{job.job_id}/results/result',
                status_code=404
            )

            with pytest.raises(DALServiceError):
                job.fetch_result(max_retries=2)

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_fetch_result_retry_exhausted(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()

        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result" xsi:type="vot:VOTable"
                        href="http://example.com/tap/async/1/results/result"/>
                </uws:results>
            </uws:job>'''

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}', text=status_response)
            rm.get(
                f'http://example.com/tap/async/{job.job_id}/results/result',
                exc=requests.exceptions.ConnectionError()
            )

            with pytest.raises(DALServiceError):
                job.fetch_result(max_retries=2)

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_fetch_result_default_no_retry(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()
        job.wait()

        status_response = '''<?xml version="1.0" encoding="UTF-8"?>
            <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0"
                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
                <uws:jobId>1</uws:jobId>
                <uws:phase>COMPLETED</uws:phase>
                <uws:results>
                    <uws:result id="result" xsi:type="vot:VOTable"
                        href="http://example.com/tap/async/1/results/result"/>
                </uws:results>
            </uws:job>'''

        with requests_mock.Mocker() as rm:
            rm.get(f'http://example.com/tap/async/{job.job_id}', text=status_response)
            rm.get(
                f'http://example.com/tap/async/{job.job_id}/results/result',
                exc=requests.exceptions.ConnectionError()
            )

            with pytest.raises(DALServiceError):
                job.fetch_result()

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_retries_transient_network_error(self, monkeypatch):
        monkeypatch.setattr('pyvo.dal.tap.sleep', lambda seconds: None)

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()

        with requests_mock.Mocker() as rm:
            rm.get(job.url, [
                {'exc': requests.exceptions.ConnectionError()},
                {'content': get_index_job("COMPLETED")},
            ])
            job.wait()

        assert rm.call_count == 2
        assert job._job.phase == "COMPLETED"

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_does_not_retry_non_transient_error(self, monkeypatch):
        monkeypatch.setattr('pyvo.dal.tap.sleep', lambda seconds: None)

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()

        with requests_mock.Mocker() as rm:
            rm.get(job.url, status_code=500)

            with pytest.raises(DALServiceError) as excinfo:
                job.wait()

        assert rm.call_count == 1
        assert not isinstance(excinfo.value, DALJobTimeoutError)

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_timeout_raises_job_timeout_error(self, monkeypatch):
        monkeypatch.setattr('pyvo.dal.tap.sleep', lambda seconds: None)

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()

        with requests_mock.Mocker() as rm:
            rm.get(job.url, content=get_index_job("EXECUTING"))

            with pytest.raises(DALJobTimeoutError) as excinfo:
                job.wait(timeout=0.3)

        assert rm.call_count >= 1
        assert isinstance(excinfo.value, DALServiceError)
        assert excinfo.value.job is job
        assert "EXECUTING" in str(excinfo.value)
        assert "HTTPSConnectionPool" not in str(excinfo.value)

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_bounds_uws_wait_parameter_below_timeout(self, monkeypatch):
        monkeypatch.setattr('pyvo.dal.tap.sleep', lambda seconds: None)

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()

        with requests_mock.Mocker() as rm:
            rm.get(job.url, content=get_index_job("COMPLETED"))
            job.wait(timeout=10)

        wait_sent = int(rm.request_history[0].qs['wait'][0])
        assert 1 <= wait_sent < 10
        assert rm.request_history[0].timeout == wait_sent + 10

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_queue_time_does_not_consume_execution_timeout(self, monkeypatch):
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        monkeypatch.setattr('pyvo.dal.tap.time.monotonic', fake_monotonic)
        monkeypatch.setattr('pyvo.dal.tap.sleep', fake_sleep)

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()

        # Spend well over execution timeout (5s) in QUEUED before executing and completing.
        responses = [
            {'content': get_index_job("QUEUED")},
            {'content': get_index_job("QUEUED")},
            {'content': get_index_job("QUEUED")},
            {'content': get_index_job("QUEUED")},
            {'content': get_index_job("QUEUED")},
            {'content': get_index_job("QUEUED")},
            {'content': get_index_job("EXECUTING")},
            {'content': get_index_job("EXECUTING")},
            {'content': get_index_job("COMPLETED")},
        ]
        with requests_mock.Mocker() as rm:
            rm.get(job.url, responses)
            job.wait(timeout=5, queue_timeout=100)

        assert job._job.phase == "COMPLETED"
        assert clock[0] > 5

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_queue_timeout_raises_job_timeout_error(self, monkeypatch):
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += max(seconds, 1.0)

        monkeypatch.setattr('pyvo.dal.tap.time.monotonic', fake_monotonic)
        monkeypatch.setattr('pyvo.dal.tap.sleep', fake_sleep)

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()

        with requests_mock.Mocker() as rm:
            rm.get(job.url, content=get_index_job("QUEUED"))
            with pytest.raises(DALJobTimeoutError) as excinfo:
                job.wait(timeout=60, queue_timeout=3)

        assert excinfo.value.job is job
        assert "QUEUED" in str(excinfo.value)

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_default_timeout_uses_job_execution_duration(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")

        # Job fixture has executionDuration=3600s -> 3600 + 60
        assert job._resolve_execution_timeout(dal.tap._UNSET) == 3660.0

        # Unlimited (0) falls back to DEFAULT_JOB_WAIT_TIMEOUT
        job._job.executionduration = 0
        assert job._resolve_execution_timeout(dal.tap._UNSET) == dal.DEFAULT_JOB_WAIT_TIMEOUT

        # Unset (None) falls back to DEFAULT_JOB_WAIT_TIMEOUT
        job._job._executionduration = None
        assert job._resolve_execution_timeout(dal.tap._UNSET) == dal.DEFAULT_JOB_WAIT_TIMEOUT

        # Explicit None stays None (unlimited)
        assert job._resolve_execution_timeout(None) is None

        job.delete()

    @pytest.mark.usefixtures('async_fixture')
    def test_wait_backoff_sleep_capped_to_remaining_budget(self, monkeypatch):
        sleep_calls = []
        monkeypatch.setattr(
            'pyvo.dal.tap.sleep', lambda seconds: sleep_calls.append(seconds))

        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore")
        job.run()

        with requests_mock.Mocker() as rm:
            rm.get(job.url, content=get_index_job("EXECUTING"))

            with pytest.raises(DALJobTimeoutError):
                job.wait(timeout=0.2)

        assert sleep_calls
        # Small tolerance for float rounding.
        # On Windows (t + 0.2) - t can come
        # out a tiny bit above 0.2.
        assert max(sleep_calls) <= 0.2 + 0.000001

        job.delete()


@pytest.mark.usefixtures("tapservice")
class TestTAPCapabilities:
    def test_no_tap_cap(self):
        svc = TAPService('http://example.com/tap')
        svc.capabilities = []
        with pytest.raises(DALServiceError) as excinfo:
            svc.get_tap_capability()
        assert str(excinfo.value) == ("Invalid TAP service:"
            " Does not expose a tr:TableAccess capability")

    def test_no_adql(self):
        svc = TAPService('http://example.com/tap')
        svc.get_tap_capability()._languages = []
        with pytest.raises(VOSIError) as excinfo:
            svc.get_tap_capability().get_adql()
        assert str(excinfo.value) == ("Invalid TAP service:"
            " Does not declare an ADQL language")

    def test_get_adql(self, tapservice):
        assert tapservice.get_tap_capability().get_adql().name == "ADQL"

    def test_missing_featurelist(self, tapservice):
        assert (
            tapservice.get_tap_capability().get_adql().get_feature_list("fump")
            == [])

    def test_get_featurelist(self, tapservice):
        features = tapservice.get_tap_capability().get_adql().get_feature_list(
            "ivo://ivoa.net/std/TAPRegExt#features-adqlgeo")
        assert {f.form for f in features} == {
            'CENTROID', 'CONTAINS', 'COORD1', 'POLYGON',
            'INTERSECTS', 'COORD2', 'BOX', 'AREA', 'DISTANCE',
            'REGION', 'CIRCLE', 'POINT'}

    def test_get_missing_feature(self, tapservice):
        assert tapservice.get_tap_capability().get_adql().get_feature(
            "ivo://ivoa.net/std/TAPRegExt#features-adqlgeo",
            "Garage") is None

    def test_get_feature(self, tapservice):
        feature = tapservice.get_tap_capability().get_adql().get_feature(
            "ivo://ivoa.net/std/TAPRegExt#features-adqlgeo",
            "AREA")
        assert feature.form == "AREA"
        assert feature.description is None

    def test_missing_udf(self, tapservice):
        assert tapservice.get_tap_capability().get_adql().get_udf("duff function") is None

    def test_get_udf(self, tapservice):
        func = tapservice.get_tap_capability().get_adql().get_udf("IVO_hasword")  # case insensitive!
        assert func.form == "ivo_hasword(haystack TEXT, needle TEXT) -> INTEGER"


def test_get_endpoint_candidates():
    # Directly instantiate the TAPService with a known base URL
    svc = TAPService("http://astroweb.projects.phys.ucl.ac.uk:8000/tap")

    # Check if the correct endpoint candidates are generated
    expected_urls = [
        "http://astroweb.projects.phys.ucl.ac.uk:8000/tap/capabilities",
        "http://astroweb.projects.phys.ucl.ac.uk:8000/capabilities"
    ]
    assert svc._get_endpoint_candidates("capabilities") == expected_urls


def test_timeout_error():
    service = TAPService('http://example.com/tap')

    with requests_mock.Mocker() as rm:
        rm.register_uri(
            'GET',
            'http://example.com/tap/capabilities',
            exc=requests.Timeout("Request timed out")
        )
        rm.register_uri(
            'GET',
            'http://example.com/capabilities',
            exc=requests.Timeout("Request timed out")
        )

        with pytest.raises(DALServiceError) as excinfo:
            _ = service.capabilities

        error_message = str(excinfo.value)
        assert "Request timed out" in error_message


def test_generic_request_exception():
    service = TAPService('http://example.com/tap')

    with requests_mock.Mocker() as rm:
        rm.register_uri(
            'GET',
            'http://example.com/tap/capabilities',
            exc=requests.RequestException("Some request error")
        )
        rm.register_uri(
            'GET',
            'http://example.com/capabilities',
            exc=requests.RequestException("Some request error")
        )

        with pytest.raises(DALServiceError) as excinfo:
            _ = service.capabilities

        error_message = str(excinfo.value)
        assert "Some request error" in error_message


def test_unexpected_exception():
    service = TAPService('http://example.com/tap')

    class CustomException(Exception):
        pass

    with requests_mock.Mocker() as rm:
        rm.register_uri(
            'GET',
            'http://example.com/tap/capabilities',
            exc=CustomException("Unexpected error occurred")
        )
        rm.register_uri(
            'GET',
            'http://example.com/capabilities',
            exc=CustomException("Unexpected error occurred")
        )

        with pytest.raises(DALServiceError) as excinfo:
            _ = service.capabilities

        error_message = str(excinfo.value)
        assert "Unable to access the capabilities endpoint at:" in error_message


def test_tap_service_initialization_error():
    with requests_mock.Mocker() as rm:
        rm.register_uri(
            'GET',
            'http://example.com/tap/capabilities',
            status_code=404
        )
        rm.register_uri(
            'GET',
            'http://example.com/capabilities',
            status_code=404
        )

        service = TAPService('http://example.com/tap')
        with pytest.raises(DALServiceError) as excinfo:
            _ = service.capabilities

        error_message = str(excinfo.value)
        assert "Unable to access the capabilities endpoint at:" in error_message
        assert "404" in error_message


def test_endpoint_connection_errors():
    service = TAPService('http://example.com/tap')

    with requests_mock.Mocker() as rm:
        rm.register_uri(
            'GET',
            'http://example.com/tap/capabilities',
            status_code=404
        )
        rm.register_uri(
            'GET',
            'http://example.com/capabilities',
            status_code=404
        )

        with pytest.raises(DALServiceError) as excinfo:
            _ = service.capabilities

        error_message = str(excinfo.value)
        assert "Unable to access the capabilities endpoint at:" in error_message
        assert "404" in error_message
        assert "The service URL is incorrect" in error_message


def test_invalid_tap_url():
    service = TAPService('not-a-url')

    with requests_mock.Mocker() as rm:
        rm.register_uri(
            'GET',
            requests_mock.ANY,
            exc=requests.exceptions.ConnectionError(
                "Failed to establish connection")
        )

        with pytest.raises(DALServiceError) as excinfo:
            _ = service.capabilities

        error_message = str(excinfo.value)
        assert "Unable to access the capabilities endpoint at:" in error_message
        assert "Connection failed" in error_message


def test_http_error_responses():
    error_codes = {
        403: "Forbidden",
        500: "Internal Server Error",
        502: "Bad Gateway",
        503: "Service Unavailable"
    }

    for code, reason in error_codes.items():
        with requests_mock.Mocker() as rm:
            rm.register_uri(
                'GET',
                'http://example.com/tap/capabilities',
                status_code=code,
                reason=reason
            )
            rm.register_uri(
                'GET',
                'http://example.com/capabilities',
                status_code=code,
                reason=reason
            )

            service = TAPService('http://example.com/tap')
            with pytest.raises(DALServiceError) as excinfo:
                _ = service.capabilities

            error_message = str(excinfo.value)
            assert "Unable to access the capabilities endpoint at:" in error_message
            assert f"{code} {reason}" in error_message


def test_network_error():
    service = TAPService('http://example.com/tap')

    with requests_mock.Mocker() as rm:
        rm.register_uri(
            'GET',
            'http://example.com/tap/capabilities',
            exc=requests.exceptions.ConnectionError(
                "Failed to establish connection")
        )
        rm.register_uri(
            'GET',
            'http://example.com/capabilities',
            exc=requests.exceptions.ConnectionError(
                "Failed to establish connection")
        )

        with pytest.raises(DALServiceError) as excinfo:
            _ = service.capabilities

        error_message = str(excinfo.value)
        assert "Unable to access the capabilities endpoint at:" in error_message
        assert "Connection failed" in error_message


@pytest.mark.remote_data
@pytest.mark.parametrize('stream_type', [BytesIO, StringIO])
def test_tap_upload_remote(stream_type):
    tmp_table = ('''<?xml version="1.0" encoding="UTF-8"?>
    <VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v1.3"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" version="1.3">
      <RESOURCE>
        <TABLE>
          <FIELD name="prop_id" datatype="char" arraysize="*">
            <DESCRIPTION>external URI for the physical artifact</DESCRIPTION>
          </FIELD>
          <DATA>
            <TABLEDATA>
              <TR>
                <TD>2013.1.01365.S</TD>
              </TR>
            </TABLEDATA>
          </DATA>
        </TABLE>
      </RESOURCE>
    </VOTABLE>''')

    if stream_type == BytesIO:
        tmp_table = tmp_table.encode()
    query = ('select top 3 proposal_id from ivoa.ObsCore oc join '
             'TAP_UPLOAD.proj_codes pc on oc.proposal_id=pc.prop_id')
    service = TAPService('https://almascience.nrao.edu/tap')

    res = service.search(query, uploads={'proj_codes': stream_type(tmp_table)})
    assert len(res) == 3
    for row in res:
        assert row['proposal_id'] == '2013.1.01365.S'


@pytest.mark.usefixtures('overflow_fixture')
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W27")
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W48")
@pytest.mark.filterwarnings("ignore::astropy.io.votable.exceptions.W06")
class TestTAPOverflowWarnings:
    """Test TAP overflow warning behavior"""

    def test_sync_no_maxrec_overflow_warning(self):
        service = TAPService('http://example.com/tap')

        with pytest.warns(DALOverflowWarning, match="Results truncated due to server limits"):
            results = service.run_sync("SELECT * FROM ivoa.obscore")
            assert len(results) == 10

    def test_sync_maxrec_exact_match_no_warning(self):
        service = TAPService('http://example.com/tap')

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            _ = service.run_sync("SELECT * FROM ivoa.obscore", maxrec=10)
            overflow_warnings = [warning for warning in w
                                 if issubclass(warning.category, DALOverflowWarning)]

            assert len(overflow_warnings) == 0, f"Unexpected overflow warnings: {overflow_warnings}"

    def test_sync_maxrec_service_truncation_warning(self):
        service = TAPService('http://example.com/tap')

        with pytest.warns(DALOverflowWarning, match="Results truncated at "
                                                    "10 records by service limits.*you requested maxrec=100"):
            results = service.run_sync("SELECT * FROM ivoa.obscore", maxrec=100)
            assert len(results) == 10

    def test_search_function_no_maxrec(self):
        with pytest.warns(DALOverflowWarning,
                          match="Results truncated due to server limits"):
            results = search('http://example.com/tap',
                             "SELECT * FROM ivoa.obscore")
            assert len(results) == 10

    def test_search_function_with_maxrec(self):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")

            _ = search('http://example.com/tap', "SELECT * FROM "
                                                 "ivoa.obscore", maxrec=10)

            overflow_warnings = [warning for warning in w
                                 if issubclass(warning.category, DALOverflowWarning)]

            assert len(overflow_warnings) == 0, f"Unexpected overflow warnings: {overflow_warnings}"

    def test_tapresults_suppresses_construction_warning(self):
        from pyvo.dal.tap import TAPResults
        from astropy.io.votable import parse as votableparse
        import requests

        response = requests.post('http://example.com/tap/sync',
                                 data={'QUERY': 'SELECT * FROM test'})
        votable = votableparse(BytesIO(response.content))

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = TAPResults(votable, url='http://test.com', session=None)
            assert len(result) == 10

    def test_tap_create_query_maxrec_tracking(self):
        service = TAPService('http://example.com/tap')

        query = service.create_query("SELECT * FROM ivoa.obscore", maxrec=10)
        assert query._client_set_maxrec == 10
        assert query["MAXREC"] == 10

        query2 = service.create_query("SELECT * FROM ivoa.obscore")
        assert query2._client_set_maxrec is None
        assert "MAXREC" not in query2

    def test_edge_case_maxrec_zero(self):
        service = TAPService('http://example.com/tap')

        query = service.create_query("SELECT * FROM ivoa.obscore", maxrec=0)
        assert query._client_set_maxrec == 0
        assert "MAXREC" not in query


@pytest.mark.usefixtures('async_fixture')
class TestTAPAsyncOverflowWarnings:
    """Test async TAP overflow warnings"""

    def test_async_job_stores_maxrec(self):
        service = TAPService('http://example.com/tap')
        job = service.submit_job("SELECT * FROM ivoa.obscore", maxrec=5)

        assert job._client_set_maxrec == 5

    def test_async_job_manual_creation_no_maxrec(self):
        job_response = '''<?xml version="1.0" encoding="UTF-8"?>
        <uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0">
            <uws:jobId>123</uws:jobId>
            <uws:phase>PENDING</uws:phase>
            <uws:quote>2025-07-29T17:34:19.638</uws:quote>
            <uws:creationTime>2025-07-28T17:34:19.638</uws:creationTime>
            <uws:executionDuration>14400</uws:executionDuration>
            <uws:destruction>2025-07-04T17:34:19.638</uws:destruction>
            <uws:parameters/>
            <uws:results/>
        </uws:job>'''

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/async/123', text=job_response)

            job = AsyncTAPJob('http://example.com/tap/async/123')

            assert job._client_set_maxrec is None
            assert job.job_id == '123'
            assert job.phase == 'PENDING'


def test_tap_integration_with_existing_tests():
    service = TAPService('http://example.com/tap')

    query = service.create_query("SELECT * FROM ivoa.obscore")
    assert query is not None
    assert hasattr(query, '_client_set_maxrec')


@pytest.mark.usefixtures('async_fixture')
class TestRateLimitError:
    """Tests for HTTP 429 rate limit error handling"""

    def test_rate_limit_error_with_retry_after_integer(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   status_code=429,
                   headers={'Retry-After': '30'},
                   text='Rate limit exceeded')

            rm.get('http://example.com/capabilities',
                   status_code=404)

            with pytest.raises(DALRateLimitError) as excinfo:
                service._get_endpoint('capabilities')

            error = excinfo.value
            assert error.retry_after_seconds == 30
            assert error.retry_after_raw == '30'
            assert error.retry_after_date is None
            assert error.code == 429
            assert "Rate limit exceeded" in str(error)
            assert "Retry after 30 seconds" in str(error)

    def test_rate_limit_error_with_retry_after_http_date(self):
        service = TAPService('http://example.com/tap')
        http_date = 'Wed, 21 Oct 2099 07:28:00 GMT'

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   status_code=429,
                   headers={'Retry-After': http_date},
                   text='Rate limit exceeded')

            rm.get('http://example.com/capabilities',
                   status_code=404)

            with pytest.raises(DALRateLimitError) as excinfo:
                service._get_endpoint('capabilities')

            error = excinfo.value
            assert error.retry_after_raw == http_date
            assert error.retry_after_date is not None
            assert error.retry_after_seconds is not None
            assert error.retry_after_seconds > 0
            assert error.code == 429
            assert http_date in str(error)

    def test_rate_limit_error_case_insensitive_header(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   status_code=429,
                   headers={'RETRY-AFTER': '60'},
                   text='Rate limit exceeded')

            rm.get('http://example.com/capabilities',
                   status_code=404)

            with pytest.raises(DALRateLimitError) as excinfo:
                service._get_endpoint('capabilities')

            error = excinfo.value
            assert error.retry_after_seconds == 60
            assert error.retry_after_raw == '60'

    def test_rate_limit_error_without_retry_after(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   status_code=429,
                   text='Rate limit exceeded')

            rm.get('http://example.com/capabilities',
                   status_code=404)

            with pytest.raises(DALRateLimitError) as excinfo:
                service._get_endpoint('capabilities')

            error = excinfo.value
            assert error.retry_after_seconds is None
            assert error.retry_after_raw is None
            assert error.retry_after_date is None
            assert error.code == 429
            assert "Rate limit exceeded" in str(error)

    def test_rate_limit_is_dal_service_error(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   status_code=429,
                   headers={'Retry-After': '30'},
                   text='Rate limit exceeded')

            rm.get('http://example.com/capabilities',
                   status_code=404)

            with pytest.raises(DALServiceError) as excinfo:
                service._get_endpoint('capabilities')

            assert isinstance(excinfo.value, DALRateLimitError)
            assert excinfo.value.retry_after_seconds == 30

    def test_rate_limit_from_except_returns_rate_limit_error(self):
        mock_response = requests.models.Response()
        mock_response.status_code = 429
        mock_response.headers = {'Retry-After': '45'}

        http_error = requests.exceptions.HTTPError(response=mock_response)

        result = DALServiceError.from_except(http_error, url='http://example.com/tap')

        assert isinstance(result, DALRateLimitError)
        assert result.retry_after_seconds == 45
        assert result.code == 429

    def test_rate_limit_on_async_job_submission(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get(requests_mock.ANY, text='<capabilities/>')

            rm.post('http://example.com/tap/async',
                    status_code=429,
                    headers={'Retry-After': '120'},
                    text='Rate limit exceeded')

            with pytest.raises(DALRateLimitError) as excinfo:
                service.run_async("SELECT * FROM table")

            error = excinfo.value
            assert error.retry_after_seconds == 120
            assert error.code == 429

    def test_rate_limit_on_tables_endpoint(self):
        with requests_mock.Mocker() as rm:
            rm.get('http://example.com/tap/capabilities',
                   text='<capabilities/>')

            rm.get('http://example.com/tap/tables',
                   status_code=429,
                   headers={'Retry-After': '60'},
                   text='Rate limit exceeded')

            service = TAPService('http://example.com/tap')

            with pytest.raises(DALRateLimitError) as excinfo:
                _ = service.tables

            error = excinfo.value
            assert error.retry_after_seconds == 60
            assert error.code == 429


def test_public_constants_accessible_from_dal():
    assert isinstance(dal.DEFAULT_JOB_POLL_TIMEOUT, (int, float))
    assert isinstance(dal.DEFAULT_JOB_WAIT_TIMEOUT, (int, float))
    assert isinstance(dal.DEFAULT_JOB_QUEUE_TIMEOUT, (int, float))
    assert isinstance(dal.DATALINK_BATCH_CALL_SIZE, int)


class TestErrorMessages:
    def test_votable_error_on_async_job_submission(self):
        service = TAPService('http://example.com/tap')

        with requests_mock.Mocker() as rm:
            rm.get(requests_mock.ANY, text='<capabilities/>')

            rm.post('http://example.com/tap/async',
                    status_code=500,
                    headers={'Content-Type': 'application/x-votable+xml'},
                    text='<VOTABLE version="1.4"><RESOURCE type="results">'
                         '<INFO name="QUERY_STATUS" value="ERROR">'
                         'Field UPLOAD: Syntax error in UPLOAD parameter (near 3)'
                         '</INFO></RESOURCE></VOTABLE>')

            with pytest.raises(DALServiceError) as excinfo:
                service.run_async("SELECT * FROM table")

            assert excinfo.value.code == 500
            assert "Syntax error in UPLOAD parameter" in str(excinfo.value)
