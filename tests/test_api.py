import json
import pytest
from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, create_engine

import hub.api as api
import hub.db as db
import hub.door as door


@pytest.fixture
def igd():
    return {
        'descr_xml': (
            '<?xml version="1.0" encoding="UTF-8"?>\r\n'
            '<d:root xmlns:d="urn:schemas-upnp-org:device-1-0">\r\n'
            '  <d:device><d:friendlyName>Routér</d:friendlyName><d:serviceList>'
            '<d:service><d:serviceType>urn:schemas-upnp-org:service:WANIPConnection:1'
            '</d:serviceType><d:controlURL>/ctl/IPConn</d:controlURL></d:service>'
            '</d:serviceList></d:device>\r\n</d:root>\r\n'
        ),
        'desc_url': 'http://192.168.1.1/root.xml',
        'source_ip': '192.168.1.2',
        'public_ip': '203.0.113.7',
    }


@pytest.fixture
def database(tmp_path, monkeypatch):
    engine = create_engine(f'sqlite:///{tmp_path / "data.sqlite"}')
    monkeypatch.setattr(db, 'engine', engine)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(db.Base(id=2, subd='test'))
        session.commit()
    yield engine
    engine.dispose()


def assign_discovery() -> int:
    task_id = db.enqueue_task(2, 'discover_upnp')
    assert db.next_task(2).id == task_id
    return task_id


@pytest.fixture
def report_upnp(database, monkeypatch):
    async def report(task_id: int, output: str, ok: bool = True) -> None:
        params = {'subd': 'test', 'task_id': str(task_id), 'task_method': 'discover_upnp'}

        async def verify_request(**kwargs):
            return {'params': params}

        monkeypatch.setattr(api, 'verify_signed_request', verify_request)
        request = Request({'type': 'http', 'client': ('192.0.2.2', 1234)})
        result = await api.task_result(request, **params, ok=ok, output=output)
        assert result.status == 'ok'

    return report


def test_parse_upnp_discovery_result(igd) -> None:
    assert door.parse_upnp_discovery_result(json.dumps(igd)) == igd
    # Discovery can succeed without a reported public IP.
    igd['public_ip'] = ''
    assert door.parse_upnp_discovery_result(json.dumps(igd)) == igd
    assert door.parse_upnp_discovery_result('null') is None
    with pytest.raises(ValueError, match="expected an IGD with four string fields"):
        door.parse_upnp_discovery_result(json.dumps({'gateway': '192.168.1.1', 'igds': []}))


@pytest.mark.parametrize('problem', ['missing', 'extra', 'non_string'])
def test_upnp_rejects_invalid_result_fields(igd, problem):
    if problem == 'missing':
        del igd['descr_xml']
    elif problem == 'extra':
        igd['status'] = 'unavailable'
    else:
        igd['desc_url'] = None
    with pytest.raises(ValueError, match="expected an IGD with four string fields"):
        door.parse_upnp_discovery_result(json.dumps(igd))


@pytest.mark.parametrize(
    'field,value',
    [
        ('source_ip', '0.0.0.0'),
        ('public_ip', '::'),
    ],
)
def test_upnp_rejects_invalid_address(igd, field, value):
    igd[field] = value
    with pytest.raises(ValueError):
        door.parse_upnp_discovery_result(json.dumps(igd))


@pytest.mark.asyncio
@pytest.mark.parametrize('xml_bytes', [25000, 1024 * 1024 + 1])
async def test_upnp_task_stores_complete_description(database, report_upnp, igd, xml_bytes):
    padding = 'x' * (xml_bytes - len(igd['descr_xml'].encode('utf-8')))
    igd['descr_xml'] = igd['descr_xml'].replace('Routér', 'Routér' + padding)
    task_id = assign_discovery()
    await report_upnp(task_id, json.dumps(igd))
    assert db.get_task(task_id).status == db.BaseTaskStatus.DONE
    with Session(database) as session:
        record = session.get(db.Base, 2).upnp.copy()
    assert record.pop('updated')
    assert record == {'status': 'succeeded', **igd}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'desc_url,descr_xml',
    [('', ' \r\n'), ('not a URL', 'not XML'), ('http://router.example/root.xml', '<root/>')],
)
async def test_upnp_task_preserves_unvalidated_description(
    database, report_upnp, igd, desc_url, descr_xml
):
    igd.update(desc_url=desc_url, descr_xml=descr_xml)
    task_id = assign_discovery()
    await report_upnp(task_id, json.dumps(igd))
    assert db.get_task(task_id).status == db.BaseTaskStatus.DONE
    with Session(database) as session:
        record = session.get(db.Base, 2).upnp
    assert record['status'] == 'succeeded'
    assert record['desc_url'] == desc_url
    assert record['descr_xml'] == descr_xml


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'output,ok,status',
    [('null', True, 'unavailable'), ('discovery failed', False, 'failed'), ('{}', True, 'failed')],
)
async def test_upnp_recheck_clears_description(database, report_upnp, igd, output, ok, status):
    with db.base_by_subd('test') as base:
        base.upnp = door.upnp_discovery_record('succeeded', igd)
    task_id = assign_discovery()
    await report_upnp(task_id, output, ok)
    expected = db.BaseTaskStatus.FAILED if status == 'failed' else db.BaseTaskStatus.DONE
    assert db.get_task(task_id).status == expected
    with Session(database) as session:
        base = session.get(db.Base, 2)
        assert base.upnp['descr_xml'] == ''
        assert base.upnp['status'] == status
        assert all(base.upnp[field] == '' for field in ('desc_url', 'source_ip', 'public_ip'))


@pytest.mark.parametrize('failure', ['queue', 'timeout', 'older_timeout'])
def test_upnp_discovery_failure_clears_only_current_description(database, igd, failure):
    with db.base_by_subd('test') as base:
        base.upnp = door.upnp_discovery_record('succeeded', igd)
    if failure == 'queue':
        door.record_upnp_discovery_failure(2)
    else:
        task_id = db.enqueue_task(2, 'discover_upnp')
        if failure == 'older_timeout':
            db.enqueue_task(2, 'discover_upnp')
        assert door.timeout_upnp_discovery(task_id, 2)
    with Session(database) as session:
        base = session.get(db.Base, 2)
        if failure == 'older_timeout':
            assert base.upnp['descr_xml'] == igd['descr_xml']
            assert base.upnp['status'] == 'succeeded'
        else:
            assert base.upnp['descr_xml'] == ''
            assert base.upnp['status'] == 'failed'


@pytest.mark.asyncio
async def test_late_upnp_results_and_retries(database, report_upnp, igd):
    older = assign_discovery()
    assert door.timeout_upnp_discovery(older, 2)
    latest = assign_discovery()
    assert door.timeout_upnp_discovery(latest, 2)

    await report_upnp(latest, json.dumps(igd))  # latest discovery can recover after timeout
    with Session(database) as session:
        saved = session.get(db.Base, 2).upnp
    assert saved['status'] == 'succeeded' and saved['descr_xml'] == igd['descr_xml']

    await report_upnp(older, 'null')  # late success on an older task
    await report_upnp(latest, 'null')  # already completed
    assert db.get_task(older).status == db.get_task(latest).status == db.BaseTaskStatus.DONE
    with Session(database) as session:
        assert session.get(db.Base, 2).upnp == saved


@pytest.mark.asyncio
async def test_upnp_task_remains_assigned_if_record_write_fails(database, report_upnp, igd):
    task_id = assign_discovery()
    with database.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER fail_upnp BEFORE UPDATE OF upnp ON base "
            "BEGIN SELECT RAISE(ABORT, 'UPnP write failed'); END"
        )
    with pytest.raises(IntegrityError, match='UPnP write failed'):
        await report_upnp(task_id, json.dumps(igd))
    assert db.get_task(task_id).status == db.BaseTaskStatus.ASSIGNED

    with database.begin() as conn:
        conn.exec_driver_sql('DROP TRIGGER fail_upnp')
    await report_upnp(task_id, json.dumps(igd))
    assert db.get_task(task_id).status == db.BaseTaskStatus.DONE
    with Session(database) as session:
        assert session.get(db.Base, 2).upnp['descr_xml'] == igd['descr_xml']
