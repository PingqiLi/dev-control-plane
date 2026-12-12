import pytest

from dcp.core.domain_map import DomainMap, MAX_BYTES

DECLARATION = b'''version = 1
[domains.client]
paths = ["app/", "tests/web"]
[domains.service]
paths = ["app/api", "jobs/send.py"]
'''


def test_segment_precedence_and_bounded_explanations():
    mapping = DomainMap.parse(DECLARATION)
    assert mapping.lookup("./app/api/route.py") == ("service", "app/api")
    assert mapping.lookup("app/apix") == ("client", "app")
    assert mapping.lookup("app/") == ("client", "app")
    assert mapping.lookup("apps") is None
    assert mapping.lookup("jobs") is None
    paths = ["app/api", "app/api", "other", "app/web"]
    result = mapping.explain(paths, limit=1)
    assert result == mapping.explain(reversed(paths), limit=1)
    assert result["domains"] == ["client", "service"]
    assert result["omitted"] == 2
    assert mapping.explain(["none"])["matches"][0]["domain"] is None


@pytest.mark.parametrize("path", ["../x", "/app", "app/../x", "app/*", "app//x", "C:/x", ".git/config",
                                  "app/./a", "app", "app/api/", ""])
def test_invalid_or_conflicting_rules(path):
    with pytest.raises(ValueError):
        DomainMap.parse(DECLARATION + f'[domains.third]\npaths = ["{path}"]'.encode())


@pytest.mark.parametrize("data", [b"", b"version=true\n[domains.app]\npaths=[]", b" " * (MAX_BYTES+1),
                                  DECLARATION + b'bad = true', DECLARATION.replace(b'"app/"', b"1")])
def test_reject_invalid_schema(data):
    with pytest.raises(ValueError):
        DomainMap.parse(data)
