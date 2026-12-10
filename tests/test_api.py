import json
import pytest
import hub.door as door


def test_parse_upnp_discovery_result() -> None:
    igd = {
        'igd_url': 'http://192.168.1.1:5000/ctl/IPConn',
        'desc_url': 'http://192.168.1.1/root.xml',
        'service_type': 'urn:schemas-upnp-org:service:WANIPConnection:1',
        'source_ip': '192.168.1.2',
        'public_ip': '203.0.113.7',
    }
    assert door.parse_upnp_discovery_result(json.dumps(igd)) == igd
    # Discovery can succeed without a reported public IP.
    igd['public_ip'] = ''
    assert door.parse_upnp_discovery_result(json.dumps(igd)) == igd
    assert door.parse_upnp_discovery_result('null') is None
    with pytest.raises(ValueError, match="expected an IGD with five string fields"):
        door.parse_upnp_discovery_result(json.dumps({'gateway': '192.168.1.1', 'igds': []}))
