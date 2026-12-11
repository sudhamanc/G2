from sc_harness import Api


def test_pg_roundtrip(api: Api) -> None:
    sid = api.make_spec()
    s, b, _ = api.call("GET", f"serviceSpecification/{sid}")
    assert s == 200 and b["lifecycleStatus"] == "active"
    print(api.outbox())
