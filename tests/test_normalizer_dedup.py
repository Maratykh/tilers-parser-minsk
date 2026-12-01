from pathlib import Path
from src.database import LeadsDatabase
from src.deduplicator import deduplicate_records, load_checkpoint, save_checkpoint_full
from src.exporter import export_crm_xlsx_bytes, export_records
from src.models import ContactRecord
from src.normalizer import (
    enrich_and_normalize_record,
    filter_without_website,
    is_minsk_or_region,
    is_social_or_directory_url,
    normalize_phone,
)


def test_normalize_phone_variants():
    assert normalize_phone("+375 (29) 123-45-67") == "+375291234567"
    assert normalize_phone("8 044 765 43 21") == "+375447654321"
    assert normalize_phone("80331112233") == "+375331112233"
    assert normalize_phone("29-555-66-77") == "+375295556677"
    assert normalize_phone("12345") == ""


def test_minsk_region_filter():
    assert is_minsk_or_region("Минск, Фрунзенский район") is True
    assert is_minsk_or_region("Борисов, Минская область") is True
    assert is_minsk_or_region("Брест") is False
    assert is_minsk_or_region("Гомель", "Работаю только по Гомелю") is False
    assert is_minsk_or_region("", "Укладка плитки в Минске +375291234567") is True


def test_deduplication_merges_sources():
    r1 = enrich_and_normalize_record(
        ContactRecord(
            name="Иван Плиточник",
            sources=["kufar"],
            description="Укладка плитки, звоните 8 (029) 111-22-33",
            region="Минск",
            price="от 35 руб/м2",
            source_url="https://www.kufar.by/item/1",
        )
    )
    r2 = enrich_and_normalize_record(
        ContactRecord(
            name="Иван Мастер",
            sources=["instagram"],
            instagram="@ivan_plitka",
            phone_primary="+375291112233",
            region="Минск",
            rating_or_followers="1200 подписчиков",
            source_url="https://www.instagram.com/ivan_plitka/",
        )
    )

    unique, merged = deduplicate_records([r1, r2])
    assert merged == 1
    assert len(unique) == 1
    assert unique[0].sources == ["kufar", "instagram"]
    assert unique[0].phone_primary == "+375291112233"
    assert unique[0].instagram == "@ivan_plitka"
    assert unique[0].price == "от 35 руб/м2"
    assert unique[0].rating_or_followers == "1200 подписчиков"


def test_checkpoint_and_export(tmp_path: Path):
    r1 = enrich_and_normalize_record(
        ContactRecord(
            name="Тест Бригада",
            sources=["yandex_maps"],
            phone_primary="+375441234567",
            region="Минск",
            source_url="https://yandex.by/maps/org/1",
        )
    )
    cp = tmp_path / "cp.jsonl"
    save_checkpoint_full(cp, [r1])
    loaded = load_checkpoint(cp)
    assert len(loaded) == 1

    csv_p, xlsx_p = export_records(loaded, tmp_path, base_name="test_out")
    assert csv_p.exists()
    assert xlsx_p.exists()


def test_filter_without_website_and_social_urls():
    assert is_social_or_directory_url("https://t.me/plitka_minsk") is True
    assert is_social_or_directory_url("https://www.instagram.com/plitka/") is True
    assert is_social_or_directory_url("https://plitka-stroy.by") is False

    no_site = enrich_and_normalize_record(
        ContactRecord(
            name="Мастер без сайта",
            sources=["kufar"],
            description="Укладка плитки в Минске, https://t.me/master_tg",
            region="Минск",
            source_url="https://www.kufar.by/item/10",
        )
    )
    has_site = enrich_and_normalize_record(
        ContactRecord(
            name="ООО ПлиткаСтрой",
            sources=["yandex_maps"],
            website="https://plitka-stroy.by",
            region="Минск",
            source_url="https://yandex.by/maps/org/10",
        )
    )

    assert no_site.website == ""
    assert no_site.telegram == "https://t.me/master_tg"
    kept, excluded = filter_without_website([no_site, has_site])
    assert excluded == 1
    assert len(kept) == 1
    assert kept[0].name == "Мастер без сайта"


def test_sqlite_crm_upsert_and_xlsx_bytes(tmp_path: Path):
    db = LeadsDatabase(tmp_path / "test_leads.db")
    r1 = enrich_and_normalize_record(
        ContactRecord(
            name="Бригада Плитка",
            sources=["kufar"],
            phone_primary="+375291234567",
            region="Минск",
            source_url="https://www.kufar.by/item/999",
        )
    )
    r2_has_site = enrich_and_normalize_record(
        ContactRecord(
            name="Контора с сайтом",
            sources=["yandex_maps"],
            website="https://stroy-test.by",
            region="Минск",
            source_url="https://yandex.by/maps/org/999",
        )
    )
    res = db.upsert_records([r1, r2_has_site], only_without_website=True)
    assert res["inserted"] == 1
    assert res["excluded_with_site"] == 1

    leads = db.list_leads(only_with_phone=True)
    assert len(leads) == 1
    lead_id = leads[0]["id"]

    updated = db.update_lead(lead_id, crm_status="Написал", notes="Отправил оффер в WhatsApp")
    assert updated is not None
    assert updated["crm_status"] == "Написал"
    assert updated["is_new"] is False

    # Re-upserting same phone merges without overwriting user's CRM status/notes
    res2 = db.upsert_records([r1], only_without_website=True)
    assert res2["merged"] == 1
    again = db.list_leads()[0]
    assert again["crm_status"] == "Написал"
    assert again["notes"] == "Отправил оффер в WhatsApp"

    xlsx_bytes = export_crm_xlsx_bytes([again])
    assert len(xlsx_bytes) > 1000


def test_offline_two_way_sync(tmp_path: Path):
    import time

    master = LeadsDatabase(tmp_path / "master.db")
    worker = LeadsDatabase(tmp_path / "worker.db")

    # Master scrapes lead A; Worker scrapes lead B offline, and both scrape lead C
    lead_a = enrich_and_normalize_record(
        ContactRecord(name="Мастер А", sources=["kufar"], phone_primary="+375291111111", source_url="https://kufar.by/item/1")
    )
    lead_c1 = enrich_and_normalize_record(
        ContactRecord(name="Мастер С", sources=["kufar"], phone_primary="+375293333333", source_url="https://kufar.by/item/3")
    )
    master.upsert_records([lead_a, lead_c1])

    lead_b = enrich_and_normalize_record(
        ContactRecord(name="Мастер Б", sources=["yandex_maps"], phone_primary="+375292222222", source_url="https://yandex.by/maps/org/2")
    )
    lead_c2 = enrich_and_normalize_record(
        ContactRecord(name="Мастер С", sources=["yandex_maps"], phone_primary="+375293333333", source_url="https://yandex.by/maps/org/3")
    )
    worker.upsert_records([lead_b, lead_c2])

    # Worker edits lead C offline later than Master
    time.sleep(1.1)
    c_worker_id = [l["id"] for l in worker.list_leads() if l["phone_primary"] == "+375293333333"][0]
    worker.update_lead(c_worker_id, crm_status="Написал", assignee="Кирилл", notes="Офлайн заметка")

    # Sync: Worker -> Master -> Worker
    w_payload = worker.export_sync_payload()
    master.apply_sync_payload(w_payload["leads"], w_payload["settings"])
    m_payload = master.export_sync_payload()
    worker.apply_sync_payload(m_payload["leads"], m_payload["settings"])

    m_leads = master.list_leads()
    w_leads = worker.list_leads()
    assert len(m_leads) == 3
    assert len(w_leads) == 3

    m_c = [l for l in m_leads if l["phone_primary"] == "+375293333333"][0]
    assert set(m_c["sources"]) == {"kufar", "yandex_maps"}
    assert m_c["crm_status"] == "Написал"
    assert m_c["assignee"] == "Кирилл"
    assert m_c["notes"] == "Офлайн заметка"


def test_priority_scoring_and_blacklist(tmp_path: Path):
    db = LeadsDatabase(tmp_path / "prio_bl.db")
    hot_rec = enrich_and_normalize_record(
        ContactRecord(
            name="Бригада Мастеров",
            entity_type="компания",
            sources=["onliner"],
            phone_primary="+375291002030",
            description="Ремонт санузла под ключ в Минске",
            rating_or_followers="5,0 Выполнил 42 заказа",
            source_url="https://s.onliner.by/profiles/1001",
        )
    )
    normal_rec = enrich_and_normalize_record(
        ContactRecord(
            name="Частник Вася",
            entity_type="частник",
            sources=["kufar"],
            description="Укладка плитки",
            source_url="https://www.kufar.by/item/1002",
        )
    )
    res = db.upsert_records([normal_rec, hot_rec])
    assert res["inserted"] == 2

    leads = db.list_leads()
    # Hot lead should be sorted first automatically
    assert leads[0]["name"] == "Бригада Мастеров"
    assert leads[0]["priority"] == "Горячий"
    assert leads[1]["priority"] == "Обычный"

    hot_only = db.list_leads(only_hot=True)
    assert len(hot_only) == 1

    # Blacklist hot_rec and verify it is ignored on future upserts
    db.add_to_blacklist(lead_id=leads[0]["id"], reason="Посредник")
    assert len(db.list_leads()) == 1
    res_again = db.upsert_records([hot_rec])
    assert res_again["inserted"] == 0
    assert res_again["excluded_blacklisted"] == 1
    assert len(db.list_leads()) == 1


def test_niches_isolation_and_sorting(tmp_path: Path):
    db = LeadsDatabase(tmp_path / "niches.db")
    db.save_niche("Секонды", "секонд хенд, сток")
    r_tiler = enrich_and_normalize_record(
        ContactRecord(name="Андрей Плиточник", sources=["kufar"], phone_primary="+375291111111", source_url="https://kufar.by/1")
    )
    r_second = enrich_and_normalize_record(
        ContactRecord(name="МегаХенд", sources=["yandex_maps"], phone_primary="", source_url="https://yandex.by/org/2")
    )
    db.upsert_records([r_tiler], niche="Плиточники")
    db.upsert_records([r_second], niche="Секонды")

    assert len(db.list_leads(niche="Плиточники")) == 1
    assert len(db.list_leads(niche="Секонды")) == 1
    assert db.list_leads(niche="Секонды")[0]["name"] == "МегаХенд"
    assert len(db.list_leads(niche="")) == 2

    # Sorting by name puts Андрей before МегаХенд
    by_name = db.list_leads(sort_by="name")
    assert by_name[0]["name"] == "Андрей Плиточник"
    # Sorting by phone puts record with phone first
    by_phone = db.list_leads(sort_by="phone")
    assert by_phone[0]["phone_primary"] == "+375291111111"

    # Toggle only_without_website=False shows leads with websites too
    r_with_site = enrich_and_normalize_record(
        ContactRecord(name="Секонд с сайтом", sources=["yandex_maps"], website="https://second.by", source_url="https://yandex.by/org/3")
    )
    db.upsert_records([r_with_site], only_without_website=False, niche="Секонды")
    assert len(db.list_leads(niche="Секонды", only_without_website=True)) == 1
    assert len(db.list_leads(niche="Секонды", only_without_website=False)) == 2

    # Clear niche wipes only that niche
    cleared = db.clear_niche_leads("Секонды")
    assert cleared == 2
    assert len(db.list_leads(niche="Секонды", only_without_website=False)) == 0
    assert len(db.list_leads(niche="Плиточники")) == 1


def test_company_name_and_kufar_account_dedup(tmp_path: Path):
    db = LeadsDatabase(tmp_path / "dedup_co.db")
    a1 = enrich_and_normalize_record(
        ContactRecord(
            name="ААЛЬФУС",
            entity_type="компания",
            sources=["kufar"],
            description="Объявление 1",
            source_url="https://www.kufar.by/item/101",
            all_source_urls=["https://www.kufar.by/item/101", "https://www.kufar.by/user/acc1"],
        )
    )
    a2 = enrich_and_normalize_record(
        ContactRecord(
            name='ООО "ААЛЬФУС"',
            entity_type="компания",
            sources=["kufar"],
            description="Объявление 2",
            source_url="https://www.kufar.by/item/102",
            all_source_urls=["https://www.kufar.by/item/102", "https://www.kufar.by/user/acc1"],
        )
    )
    # Two different Alexeys without phone/account should NOT merge
    x1 = enrich_and_normalize_record(
        ContactRecord(name="Алексей", entity_type="частник", sources=["kufar"], source_url="https://www.kufar.by/item/201")
    )
    x2 = enrich_and_normalize_record(
        ContactRecord(name="Алексей", entity_type="частник", sources=["kufar"], source_url="https://www.kufar.by/item/202")
    )
    res = db.upsert_records([a1, a2, x1, x2], niche="Плиточники")
    assert res["inserted"] == 3
    assert res["merged"] == 1
    assert len(db.list_leads(niche="Плиточники")) == 3


def test_solo_handyman_filter(tmp_path: Path):
    db = LeadsDatabase(tmp_path / "solo_filter.db")
    solo = enrich_and_normalize_record(
        ContactRecord(
            name="Вася",
            entity_type="частник",
            sources=["kufar"],
            description="Собираю шкафы недорого, работаю один",
            source_url="https://www.kufar.by/item/501",
        )
    )
    workshop = enrich_and_normalize_record(
        ContactRecord(
            name="МебельПро",
            entity_type="частник",
            sources=["kufar"],
            phone_primary="+375291234567",
            description="Шкафы купе на заказ, собственное производство и цех, договор, рассрочка",
            source_url="https://www.kufar.by/item/502",
        )
    )
    shop = enrich_and_normalize_record(
        ContactRecord(
            name="Винтаж стиль",
            entity_type="неизвестно",
            sources=["yandex_maps"],
            phone_primary="+375293697110",
            source_url="https://yandex.by/maps/org/503",
        )
    )

    res = db.upsert_records([solo, workshop, shop], niche="Кухни и шкафы (цех)", skip_solo=True)
    assert res["excluded_solo"] == 1
    assert res["inserted"] == 2
    leads = db.list_leads(niche="Кухни и шкафы (цех)")
    names = {l["name"] for l in leads}
    assert "Вася" not in names
    assert "МебельПро" in names
    assert "Винтаж стиль" in names
    mebel = [l for l in leads if l["name"] == "МебельПро"][0]
    assert mebel["priority"] == "Горячий"
    assert len(db.list_leads(niche="Кухни и шкафы (цех)", source="kufar")) == 1
    assert len(db.list_leads(niche="Кухни и шкафы (цех)", source="yandex_maps")) == 1
