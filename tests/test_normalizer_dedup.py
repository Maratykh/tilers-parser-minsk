from pathlib import Path
from src.deduplicator import deduplicate_records, load_checkpoint, save_checkpoint_full
from src.exporter import export_records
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
