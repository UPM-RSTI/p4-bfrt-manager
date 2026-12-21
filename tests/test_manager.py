import json
import pytest

from bfrt_manager import BFRTException, WriteOperation

LPM = "pipe.Ingress.ipv4_lpm"
ACL = "pipe.Ingress.acl"

ROUTE = {
    "table-name": LPM,
    "match-fields": {"hdr.ipv4.dst_addr": {"value": "10.0.0.0", "prefix_len": 8}},
    "match-annotations": {"hdr.ipv4.dst_addr": "ipv4"},
    "action-name": "Ingress.forward",
    "action-params": {"port": 0, "dst_mac": "00:10:94:00:00:01"},
    "action-annotations": {"dst_mac": "mac"},
}

PORT0 = {
    "table-name": "$PORT",
    "match-fields": {"$DEV_PORT": 0},
    "action-params": {"$SPEED": "BF_SPEED_100G", "$FEC": "BF_FEC_TYP_NONE", "$PORT_ENABLE": True},
}


def test_tables(manager):
    assert "$PORT" in manager.get_all_tables()
    assert "$PORT" not in manager.get_tables()
    assert set(manager.get_tables()) == {LPM, ACL}


def test_insert_and_read_back_roundtrip(manager):
    assert manager.table_entry_insert_from_json(ROUTE) == 1
    entries = manager.get_table_entries(LPM)
    assert entries == [ROUTE]


def test_port_zero_roundtrip(manager):
    manager.table_entry_insert_from_json(json.dumps([PORT0]))
    [entry] = manager.get_table_entries("$PORT")
    assert entry["match-fields"] == {"$DEV_PORT": 0}
    assert entry["action-params"]["$PORT_ENABLE"] is True


def test_ternary_wildcard_and_range(manager):
    entry = {
        "table-name": ACL,
        "match-fields": {
            "ig_port": 0,
            "src_addr": {"value": 0, "mask": 0},
            "l4_port": {"low": 80, "high": 90},
            "$MATCH_PRIORITY": 1,
        },
        "action-name": "Ingress.drop",
    }
    manager.table_entry_insert_from_json(entry)
    [read] = manager.get_table_entries(ACL)
    assert read["match-fields"] == {"ig_port": 0, "l4_port": {"low": 80, "high": 90},
                                    "$MATCH_PRIORITY": 1}


def test_annotations_not_duplicated(manager, client):
    manager.table_entry_insert_from_json(ROUTE)
    manager.table_entry_delete_from_json(ROUTE)
    manager.table_entry_insert_from_json(ROUTE)
    anns = client.bfrt_get_key_field_annotations(manager.get_table(LPM), "hdr.ipv4.dst_addr")
    assert anns == "ipv4"


def test_duplicate_insert_raises(manager):
    manager.table_entry_insert_from_json(ROUTE)
    with pytest.raises(BFRTException):
        manager.table_entry_insert_from_json(ROUTE)


def test_update_modifies(manager):
    manager.table_entry_insert_from_json(ROUTE)
    changed = dict(ROUTE, **{"action-params": {"port": 7, "dst_mac": "00:00:00:00:00:07"}})
    manager.table_entry_update_from_json(changed)
    [entry] = manager.get_table_entries(LPM)
    assert entry["action-params"]["port"] == 7


def test_update_missing_entry_raises(manager):
    with pytest.raises(BFRTException):
        manager.table_entry_operation_from_json(ROUTE, WriteOperation.update)


def test_bad_entry_does_not_hit_other_table(manager):
    bad = {"match-fields": {"hdr.ipv4.dst_addr": 1}}  # no table-name
    with pytest.raises(BFRTException) as exc:
        manager.table_entry_insert_from_json([ROUTE, bad, PORT0])
    assert "entry #1" in str(exc.value)
    # the valid entries were still applied, and nothing else
    assert len(manager.get_table_entries(LPM)) == 1
    assert len(manager.get_table_entries("$PORT")) == 1


def test_delete_and_counts(manager):
    manager.table_entry_insert_from_json(ROUTE)
    assert manager.count_table_entries(LPM) == 1
    assert manager.count_active_entries() == 1
    manager.table_entry_delete_from_json(ROUTE)
    assert manager.count_table_entries(LPM) == 0


def test_delete_missing_raises(manager):
    with pytest.raises(BFRTException):
        manager.table_entry_delete_from_json(ROUTE)


def test_delete_tables(manager):
    manager.table_entry_insert_from_json(ROUTE)
    manager.delete_tables()
    assert manager.count_active_entries() == 0


def test_resource_api(manager):
    assert manager.get_resource_keys() == ["table"]
    assert manager.insert_operation("/tables/table/x", ROUTE) is True
    assert manager.get_resource_entries("table") == [[ROUTE]]
    with pytest.raises(BFRTException):
        manager.get_resource_entries("counter")
    with pytest.raises(BFRTException):
        manager.apply_operation("counter", ROUTE, WriteOperation.insert)


def test_filtered_read(manager):
    manager.table_entry_insert_from_json(ROUTE)
    other = dict(ROUTE, **{"match-fields": {"hdr.ipv4.dst_addr": {"value": "192.168.0.0",
                                                                  "prefix_len": 16}}})
    manager.table_entry_insert_from_json(other)
    got = manager.get_table_entries(LPM, match_map=other["match-fields"])
    assert got == [other]


def test_print_spec(manager, capsys):
    manager.print_table_entries_spec("ipv4_lpm")
    out = capsys.readouterr().out
    assert f"table-name: '{LPM}'" in out
    assert "Ingress.forward" in out and "dst_mac" in out
    assert "bytes, " not in out  # choices column no longer repeats the type
    manager.print_table_entries_spec("$PORT")
    out = capsys.readouterr().out
    assert "$SPEED" in out and "BF_SPEED_25G" in out


def test_choices(manager, client):
    field = client.bfrt_get_action_data_field(manager.get_table("$PORT"), None, "$SPEED")
    assert field["choices"] == "BF_SPEED_10G, BF_SPEED_25G, BF_SPEED_100G"
    field = client.bfrt_get_action_data_field(manager.get_table(LPM), "Ingress.forward", "port")
    assert field["choices"] == ""


def test_unknown_table_suggests(manager):
    with pytest.raises(BFRTException) as exc:
        manager.get_table("ipv4_lmp")
    assert "not found" in str(exc.value) and "pipe.Ingress.ipv4_lpm" in str(exc.value)


def test_defaultonly_action(manager, capsys):
    entry = {k: v for k, v in ROUTE.items() if not k.startswith("action")}
    entry["action-name"] = "Ingress.miss"
    with pytest.raises(BFRTException) as exc:
        manager.table_entry_insert_from_json(entry)
    assert "set_default_entry" in str(exc.value)
    manager.set_default_entry(LPM, "Ingress.miss")
    assert manager.get_default_entry(LPM)["action-name"] == "Ingress.miss"
    manager.print_table_entries_spec(LPM)
    assert "'Ingress.miss' (default action only)" in capsys.readouterr().out


def test_annotations_from_json_new_session(client):
    from bfrt_manager import BFRTManager
    writer = BFRTManager(0, "fake", 50052, client=client)
    writer.table_entry_insert_from_json(ROUTE)
    # A new session does not know the annotations: strip them from the
    # client to simulate it, then restore them from the JSON file.
    table = writer.get_table(LPM)
    for f in table.info.key_dict.values():
        f.annotations = [a for a in f.annotations if a.name != "$client_annotation"]
    for a in table.info.action_dict.values():
        for f in a.data_dict.values():
            f.annotations = [x for x in f.annotations if x.name != "$client_annotation"]
    [plain] = writer.get_table_entries(LPM)
    assert isinstance(plain["match-fields"]["hdr.ipv4.dst_addr"]["value"], int)
    assert writer.set_annotations_from_json([ROUTE, PORT0]) == 1
    assert writer.get_table_entries(LPM) == [ROUTE]


# --- WriteOperation from other modules (e.g. the TeraFlowSDN P4 driver) ---

import enum as _enum

from bfrt_manager.manager import as_write_operation


class _ForeignWriteOperation(_enum.Enum):
    insert = 1
    update = 2
    delete = 3


def test_as_write_operation_accepts_foreign_enums_and_names():
    assert as_write_operation(_ForeignWriteOperation.insert) is WriteOperation.insert
    assert as_write_operation(_ForeignWriteOperation.update) is WriteOperation.update
    assert as_write_operation("delete") is WriteOperation.delete
    assert as_write_operation(WriteOperation.insert) is WriteOperation.insert


def test_as_write_operation_rejects_unknown():
    with pytest.raises(BFRTException):
        as_write_operation("upsert")


def test_table_entry_operation_with_foreign_enum(manager):
    """A foreign enum (TeraFlowSDN driver) must really write, not be a silent no-op."""
    assert manager.table_entry_operation_from_json(ROUTE, _ForeignWriteOperation.insert) == 1
    assert len(manager.get_table_entries(LPM)) == 1
    manager.apply_operation("table", ROUTE, _ForeignWriteOperation.delete)
    assert manager.get_table_entries(LPM) == []


# --- Upsert: TeraFlowSDN driver semantics (insert of an existing entry modifies it) ---

ROUTE_PORT_1 = dict(ROUTE, **{"action-params": {"port": 1, "dst_mac": "00:10:94:00:00:01"}})


def test_insert_existing_entry_is_an_error_by_default(manager):
    manager.table_entry_operation_from_json(ROUTE, WriteOperation.insert)
    with pytest.raises(BFRTException):
        manager.table_entry_operation_from_json(ROUTE_PORT_1, WriteOperation.insert)


def test_apply_operation_insert_existing_entry_modifies_it(manager):
    manager.apply_operation("table", ROUTE, WriteOperation.insert)
    manager.apply_operation("table", ROUTE_PORT_1, WriteOperation.insert)
    entries = manager.get_table_entries(LPM)
    assert len(entries) == 1
    assert entries[0]["action-params"]["port"] == 1


def test_apply_operation_update_missing_entry_inserts_it(manager):
    manager.apply_operation("table", ROUTE, WriteOperation.update)
    assert len(manager.get_table_entries(LPM)) == 1


def test_apply_operation_strict_when_requested(manager):
    manager.apply_operation("table", ROUTE, WriteOperation.insert, upsert=False)
    with pytest.raises(BFRTException):
        manager.apply_operation("table", ROUTE_PORT_1, WriteOperation.insert, upsert=False)


def test_upsert_without_add_or_mod_support(manager):
    """Tables such as $pre.node/$pre.mgid reject AddOrMod (UNIMPLEMENTED)."""
    def unsupported(*_args, **_kwargs):
        raise RuntimeError("UNIMPLEMENTED, 'Table AddOrMod failed Operation not supported'")
    manager._resolve_table(LPM).entry_add_or_mod = unsupported  # pylint: disable=protected-access
    manager.apply_operation("table", ROUTE, WriteOperation.insert)
    manager.apply_operation("table", ROUTE_PORT_1, WriteOperation.insert)
    entries = manager.get_table_entries(LPM)
    assert len(entries) == 1
    assert entries[0]["action-params"]["port"] == 1
