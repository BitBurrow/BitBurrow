import json
import pytest
from fastapi import Request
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


def test_parse_upnp_discovery_result(igd) -> None:
    assert door.parse_upnp_discovery_result(json.dumps(igd)) == igd
    # Discovery can succeed without a reported public IP.
    igd['public_ip'] = ''
    assert door.parse_upnp_discovery_result(json.dumps(igd)) == igd
    assert door.parse_upnp_discovery_result('null') is None
    with pytest.raises(ValueError, match="expected an IGD with four string fields"):
        door.parse_upnp_discovery_result(json.dumps({'gateway': '192.168.1.1', 'igds': []}))


@pytest.mark.parametrize('problem', ['empty', 'oversized', 'multibyte', 'missing', 'extra'])
def test_parse_upnp_discovery_rejects_invalid_description(igd, problem):
    if problem == 'empty':
        igd['descr_xml'] = ' \r\n'
    elif problem == 'oversized':
        igd['descr_xml'] = 'x' * (1_048_576 + 1)
    elif problem == 'multibyte':
        igd['descr_xml'] = 'é' * (1_048_576 // 2 + 1)
    elif problem == 'missing':
        del igd['descr_xml']
    else:
        igd['service_type'] = 'urn:schemas-upnp-org:service:WANIPConnection:1'
    with pytest.raises(ValueError):
        door.parse_upnp_discovery_result(json.dumps(igd))


@pytest.mark.asyncio
@pytest.mark.parametrize('xml_bytes', [25000, 1_048_576])
async def test_upnp_task_stores_complete_description(database, monkeypatch, igd, xml_bytes):
    padding = 'x' * (xml_bytes - len(igd['descr_xml'].encode('utf-8')))
    igd['descr_xml'] = igd['descr_xml'].replace('Routér', 'Routér' + padding)
    output = json.dumps(igd)
    task_id = db.enqueue_task(2, 'discover_upnp')
    assert db.next_task(2).id == task_id

    async def verify_request(**kwargs):
        return {'params': {'subd': 'test', 'task_id': str(task_id), 'task_method': 'discover_upnp'}}

    monkeypatch.setattr(api, 'verify_signed_request', verify_request)
    result = await api.task_result(
        Request({'type': 'http', 'client': ('192.0.2.2', 1234)}),
        subd='test',
        task_id=str(task_id),
        task_method='discover_upnp',
        ok=True,
        output=output,
    )
    assert result.status == 'ok'
    assert db.get_task(task_id).status == db.BaseTaskStatus.DONE
    with Session(database) as session:
        base = session.get(db.Base, 2)
        assert base.upnp['descr_xml'] == igd['descr_xml']
        assert base.upnp['status'] == 'succeeded'
        assert set(base.upnp) == {
            'updated',
            'status',
            'descr_xml',
            'desc_url',
            'source_ip',
            'public_ip',
        }
        assert base.upnp['desc_url'] == igd['desc_url']


@pytest.mark.parametrize(
    'output,ok,status',
    [('null', True, 'unavailable'), ('discovery failed', False, 'failed'), ('{}', True, 'failed')],
)
def test_upnp_recheck_clears_description(database, igd, output, ok, status):
    with db.base_by_subd('test') as base:
        door.UpnpDiscoveryTaskResult(json.dumps(igd), True).finish(base)
    with db.base_by_subd('test') as base:
        door.UpnpDiscoveryTaskResult(output, ok).finish(base)
    with Session(database) as session:
        base = session.get(db.Base, 2)
        assert base.upnp['descr_xml'] == ''
        assert base.upnp['status'] == status
        assert all(base.upnp[field] == '' for field in ('desc_url', 'source_ip', 'public_ip'))


@pytest.mark.parametrize('failure', ['queue', 'timeout', 'older_timeout'])
def test_upnp_discovery_failure_clears_only_current_description(database, igd, failure):
    with db.base_by_subd('test') as base:
        door.UpnpDiscoveryTaskResult(json.dumps(igd), True).finish(base)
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
