from io import BytesIO

from alembic import command
from openpyxl import load_workbook
import pytest
from sqlalchemy import MetaData, Table, text
from sqlalchemy.exc import IntegrityError

from app.database import SCHEMA_HEAD, make_engine, migrate, migrations_config
from conftest import login
from test_master_actions import selection
from test_stage3 import DAY, commit, post, preview, quote, store_payload, warehouse, xlsx


def test_migrate_store_mode_without_rewriting_store_or_day(settings):
    engine = make_engine(settings)
    previous = "0006_group_workflows"
    migrate(engine, previous)
    with engine.begin() as conn:
        metadata = MetaData()
        common = dict(revision=5, created_at=1, updated_at=2, crs="GCJ02", location_source="历史", address="原地址")
        conn.execute(Table("warehouses", metadata, autoload_with=conn).insert(),
                     dict(id="W", code="W", name="旧仓库", departure_time="08:00", **common))
        conn.execute(Table("stores", metadata, autoload_with=conn).insert(),
                     dict(id="S", code="S", name="旧门店", city="合肥市", warehouse_id="W",
                          business_open="08:00", business_close="18:00", close_day_offset=0,
                          unload_minutes=10, common_unit_price="0", **common))
        conn.execute(Table("store_days", metadata, autoload_with=conn).insert(),
                     dict(store_id="S", delivery_date=DAY, revision=1))
        original = dict(conn.execute(text("SELECT * FROM stores")).mappings().one())
    migrate(engine)
    migrate(engine)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == SCHEMA_HEAD
        assert conn.execute(text("SELECT * FROM stores")).mappings().one() == {**original, "delivery_mode": "AUTO"}
        assert conn.scalar(text("SELECT store_id FROM store_days")) == "S"
        assert not conn.execute(text("PRAGMA foreign_key_check")).all()
        with pytest.raises(IntegrityError):
            conn.execute(text("UPDATE stores SET delivery_mode='INVALID'"))
        conn.execute(text("UPDATE stores SET delivery_mode='COMMON_ONLY'"))
    with pytest.raises(RuntimeError, match="不能无损降级"), engine.begin() as conn:
        cfg = migrations_config()
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, previous)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT delivery_mode FROM stores")) == "COMMON_ONLY"
        conn.execute(text("UPDATE stores SET delivery_mode='AUTO'"))
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, previous)
        assert conn.execute(text("SELECT * FROM stores")).mappings().one() == original
        assert not conn.execute(text("PRAGMA foreign_key_check")).all()
    engine.dispose()


def test_edit_mode_limits_availability_without_erasing_prices(client):
    login(client)
    w, q = warehouse(client), quote(client)
    store = post(client, "stores", store_payload(w, q, common_unit_price="0"))
    assert store["delivery_mode"] == "AUTO"
    url = "/api/stores/" + store["id"]
    for invalid in [None, "", "INVALID"]:
        response = client.patch(url, json={"expected_revision": 1, "delivery_mode": invalid})
        assert response.status_code == 422 and response.json()["details"][0]["field"] == "delivery_mode"
    for revision, mode in enumerate(["COMMON_ONLY", "DEDICATED_ONLY", "AUTO"], 1):
        response = client.patch(url, json={"expected_revision": revision, "delivery_mode": mode})
        assert response.status_code == 200
        row = client.get(url, params={"delivery_date": DAY}).json()
        assert row["delivery_mode"] == mode
        assert row["common_unit_price"] == "0" and row["dedicated_quote_version"]["quote_id"] == q["id"]
        assert row["common_available"] == (mode != "DEDICATED_ONLY")
        assert row["dedicated_config_ready"] == row["dedicated_quote_available"] == (mode != "COMMON_ONLY")
        assert not row["dedicated_config_missing"]
        result = client.post("/api/master-data/compatibility", json={"store_ids": [row["id"]], "delivery_date": DAY}).json()
        assert result["compatible"] == bool(result["groups"]) == (mode != "COMMON_ONLY")


def test_store_batch_validation_and_legacy_client_update(client):
    login(client)
    w = warehouse(client)
    a = post(client, "stores", store_payload(w))
    b = post(client, "stores", store_payload(w, code="S02"))
    batch = selection(a, b)
    url = "/api/master-data/stores/bulk-update"
    assert client.post(url, json={**batch, "changes": {"delivery_mode": "BAD"}}).status_code == 422
    assert client.post(url, json={**batch, "changes": {"delivery_mode": "DEDICATED_ONLY"}}).json()["updated"] == 2
    assert client.post(url, json={**batch, "changes": {"delivery_mode": "AUTO"}}).status_code == 409
    edited = client.patch("/api/stores/" + a["id"], json={"expected_revision": 2, "name": "旧版修改"})
    assert edited.status_code == 200 and edited.json()["delivery_mode"] == "DEDICATED_ONLY"
    stores = client.get("/api/master-data/management").json()["stores"]
    assert [s["delivery_mode"] for s in stores] == ["DEDICATED_ONLY"] * 2


def test_store_excel_labels_old_template_and_roundtrip(client):
    login(client)
    w = warehouse(client)
    base = {"门店名称": "测试", "地址": "测试地址", "出货仓编号": w["code"], "营业开始": "08:00",
            "营业结束": "18:00", "闭店跨日天数": 0, "卸货分钟数": 10, "共配每件单价": "0"}
    labels = ["专车配送", "共配", "专车+共配"]
    rows = [{**base, "门店编号": f"S{i}", "配送方式": label} for i, label in enumerate(labels)]
    bad = preview(client, "stores", xlsx(client, "stores", [rows[0], {**rows[1], "配送方式": "未知"}]))
    assert bad["errors"][0]["field"] == "配送方式" and bad["errors"][0]["row"] == 3
    assert commit(client, bad).status_code == 422
    assert not client.get("/api/stores").json()["items"]
    assert commit(client, preview(client, "stores", xlsx(client, "stores", rows))).status_code == 200
    stores = client.get("/api/stores").json()["items"]
    modes = ["DEDICATED_ONLY", "COMMON_ONLY", "AUTO"]
    assert [s["delivery_mode"] for s in stores] == modes
    export = client.post("/api/master-data/stores/export.xlsx", json=selection(*stores))
    wb = load_workbook(BytesIO(export.content))
    ws = wb["数据"]
    col = [cell.value for cell in ws[1]].index("配送方式") + 1
    assert any(set(d.formula1.strip('"').split(",")) == set(labels) and ws.cell(2, col).coordinate in d
               for d in ws.data_validations.dataValidation)
    assert {ws.cell(i, 1).value: ws.cell(i, col).value for i in range(2, 5)} == dict(zip(["S0", "S1", "S2"], labels))
    changed = client.patch("/api/stores/" + stores[0]["id"],
                           json={"expected_revision": stores[0]["revision"], "delivery_mode": "COMMON_ONLY"})
    assert changed.status_code == 200
    assert commit(client, preview(client, "stores", export.content)).status_code == 200
    assert client.get("/api/stores/" + stores[0]["id"]).json()["delivery_mode"] == "DEDICATED_ONLY"
    for i in range(2, 5):
        ws.cell(i, col).value = None
    ws.append(["S3", *(cell.value for cell in ws[2][1:])])
    for legacy in [False, True]:
        if legacy:
            ws.delete_cols(col)
            ws.cell(5, 1).value = "S4"
        ws.cell(2, 2).value = "旧模板" if legacy else "留空更新"
        output = BytesIO()
        wb.save(output)
        assert commit(client, preview(client, "stores", output.getvalue())).status_code == 200
        stores = client.get("/api/stores").json()["items"]
        modes.append("AUTO")
        assert [s["delivery_mode"] for s in stores] == modes
    wb.close()
