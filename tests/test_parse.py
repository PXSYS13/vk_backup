"""Разбор страниц архива ВК: даты, текст, вложения, все разделы."""

import time

import fake_archive
import pytest

from vkbackup import parse
from vkbackup.archive import Archive, NotAnArchive, decode


def _ts(y, mo, d, h=0, mi=0, s=0):
    return int(time.mktime((y, mo, d, h, mi, s, 0, 0, -1)))


@pytest.mark.parametrize("text, expected", [
    ("28 мая 2013 в 9:05:48", _ts(2013, 5, 28, 9, 5, 48)),
    ("Вы 7 мая 2026 в 21:15", _ts(2026, 5, 7, 21, 15)),
    ("27 мая 2008", _ts(2008, 5, 27)),
    ("1 сентября 2020 в 10:00", _ts(2020, 9, 1, 10, 0)),
    ("31 дек 2014 в 23:59:59", _ts(2014, 12, 31, 23, 59, 59)),
    ("вчера", None),
])
def test_parse_date(text, expected):
    assert parse.parse_date(text) == expected


def test_text_of_keeps_lines_and_entities():
    assert parse.text_of("Смотри &#128049;<br>вторая  строка &amp; <b>жирно</b>") == "Смотри 🐱\nвторая строка & жирно"


def test_owner_from_link():
    assert parse.owner_from_link("https://vk.com/id2002") == 2002
    assert parse.owner_from_link("https://vk.com/club77") == -77
    assert parse.owner_from_link("https://vk.ru/public5") == -5
    assert parse.owner_from_link("https://vk.com/durov") is None
    assert parse.owner_from_link("https://evil.com/vk.com/id1x") is None


def test_file_urls_only_from_vk_storage():
    assert parse.is_file_url(fake_archive.PHOTO_URL)
    assert parse.is_file_url(fake_archive.VOICE_URL)
    assert parse.is_file_url(fake_archive.THUMB_URL)
    assert not parse.is_file_url("https://vk.com/doc1_2")          # страница ВК — нужен вход
    assert not parse.is_file_url("https://userapi.com.evil.ru/x.jpg")
    assert not parse.is_file_url("https://example.org/x.jpg")
    assert not parse.is_file_url("javascript:alert(1)")


def test_decode_detects_encoding():
    text = "Привет, ёжик"
    assert decode(text.encode("cp1251")) == text
    assert decode(text.encode("utf-8")) == text
    assert decode(b"\xef\xbb\xbf" + text.encode("utf-8")) == text


@pytest.fixture
def archive(archive_zip):
    with Archive(archive_zip) as a:
        yield a


def test_archive_owner_and_names(archive):
    assert archive.owner_id() == fake_archive.OWNER_ID
    assert archive.names(r"messages/-?\d+/messages\d+\.html") == [
        "messages/2000000001/messages0.html", "messages/2002/messages0.html", "messages/2002/messages50.html"]


def test_archive_zip_with_top_folder_and_plain_folder(tmp_path):
    z = fake_archive.build(tmp_path / "a.zip", top_folder="Archive/")
    with Archive(z) as a:
        assert a.exists("messages/index-messages.html")
    d = fake_archive.build(tmp_path / "unpacked", as_zip=False, top_folder="Archive/", encoding="utf-8")
    with Archive(d) as a:
        assert a.owner_id() == fake_archive.OWNER_ID


def test_not_an_archive(tmp_path):
    (tmp_path / "x.zip").write_bytes(b"not a zip")
    with pytest.raises(NotAnArchive):
        Archive(tmp_path / "x.zip")
    (tmp_path / "empty").mkdir()
    with pytest.raises(NotAnArchive):
        Archive(tmp_path / "empty")
    with pytest.raises(NotAnArchive):
        Archive(tmp_path / "missing.zip")


def test_read_refuses_paths_outside_list(archive):
    with pytest.raises(FileNotFoundError):
        archive.read("../../etc/passwd")


def test_messages_page(archive):
    msgs = parse.messages_page(archive.read("messages/2002/messages0.html"))
    by_id = {m["id"]: m for m in msgs}
    assert sorted(by_id) == [102, 103, 104, 105]
    m = by_id[105]
    assert m["from_id"] == 2002 and m["from_name"] == "Пётр Тестов" and not m["out"]
    assert m["text"] == "Смотри 🐱\nвторая строка"
    assert m["date"] == _ts(2015, 1, 2, 10, 0, 5)
    assert m["attachments"] == [{"kind": "photo", "label": "Фотография", "url": fake_archive.PHOTO_URL}]
    assert by_id[104]["out"] and by_id[104]["edited"] and by_id[104]["text"] == "исправленное"
    kinds = [a["kind"] for a in by_id[103]["attachments"]]
    assert kinds == ["voice", "fwd", "deleted"]
    assert by_id[103]["attachments"][0]["link"] == "https://vk.com/doc2002_1"
    files = by_id[102]["attachments"]
    assert [a["kind"] for a in files] == ["file", "file", "video", "sticker", "link"]
    assert files[0]["url"] == fake_archive.DOC_URL
    assert "url" not in files[1] and files[1]["link"] == "https://vk.com/doc1001_8"
    assert files[4]["link"] == "https://example.org/x?a=1&b=2"
    # Пагинацию внизу страницы не принимаем за текст сообщения
    assert "service" not in by_id[102]


def test_message_without_kludges_and_service(archive):
    older = {m["id"]: m for m in parse.messages_page(archive.read("messages/2002/messages50.html"))}
    assert older[101]["text"] == "С наступающим!"
    assert older[100]["text"] == "Привет & пока <b>"
    chat = {m["id"]: m for m in parse.messages_page(archive.read("messages/2000000001/messages0.html"))}
    assert chat[201]["service"] == "Анна Пример вышла из чата" and chat[201]["text"] == ""
    assert chat[200]["from_id"] == -77


def test_chat_list_and_crumbs(archive):
    assert parse.chat_list(archive.read("messages/index-messages.html")) == [
        ("2002", "Пётр Тестов"), ("2000000001", 'Беседа "Друзья"')]
    assert parse.crumbs(archive.read("messages/2002/messages0.html"))[-1] == "Пётр Тестов"


def test_profile_friends_photos(archive):
    info = parse.page_info(archive.read("profile/page-info.html"))
    assert info["name"] == "Иван Проверкин"
    assert info["avatar_url"] == fake_archive.AVATAR_URL
    assert ("Дата рождения", "01.02.1990") in info["info"]
    friends = parse.friends_page(archive.read("profile/friends0.html"))
    assert friends[0] == {"id": 2002, "name": "Пётр Тестов", "link": "https://vk.com/id2002",
                          "added": _ts(2026, 3, 26, 13, 23)}
    albums = parse.album_list(archive.read("photos/photo-albums.html"))
    assert [a["key"] for a in albums] == ["555", "-7"]
    photos = parse.photos_page(archive.read("photos/photo-albums/555.html"))
    assert photos == [{"key": "1001_9001", "url": fake_archive.PHOTO_URL,
                       "link": "https://vk.com/photo1001_9001", "text": "Закат",
                       "date": _ts(2014, 5, 6, 23, 5)}]


def test_videos_music_docs_wall(archive):
    videos = parse.videos_page(archive.read("video/video-albums/-1.html"))
    assert videos[0]["key"] == "1001_5" and videos[0]["title"] == "Мой ролик"
    assert videos[0]["duration"] == "1:17:36" and videos[0]["views"] == 30
    assert videos[0]["thumb_url"] == fake_archive.THUMB_URL
    tracks = parse.audios_page(archive.read("audio/audio-albums/1/audios0.html"))
    assert tracks == [{"artist": "Кино", "title": "Группа крови", "duration": "4:45"},
                      {"artist": "", "title": "Без исполнителя", "duration": "0:30"}]
    docs = parse.documents_page(archive.read("profile/documents.html"))
    assert docs[0]["title"] == "report.pdf" and docs[0]["url"] is None
    posts = parse.wall_page(archive.read("wall/wall0.html"))
    assert posts[0]["id"] == 10 and posts[0]["out"] and posts[0]["text"] == "Первая запись"
    assert posts[0]["comments_page"] == "10/comments0.html" and posts[0]["comments_count"] == 1
    assert posts[0]["attachments"][0]["link"] == "https://vk.com/photo1001_9002"
    assert posts[1]["author"] == "Пётр Тестов" and posts[1]["author_id"] == 2002
    comments = parse.wall_page(archive.read("wall/10/comments0.html"))
    assert comments[0]["id"] == 12 and comments[0]["post_id"] == 10 and comments[0]["author"] == "Анна Пример"


def test_parse_edge_cases_and_old_archive_variants(tmp_path):
    # Английские даты и даты до 1970 года (на Windows mktime бросает OSError)
    assert parse.parse_date("28 May 2013 at 9:05:48 pm") == _ts(2013, 5, 28, 21, 5, 48)
    assert parse.parse_date("1 янв 1960 в 0:00:00") is None
    # Чужой домен с vk.com в пути не считается ссылкой на профиль ВК
    assert parse.owner_from_link("https://evil.com/vk.com/id1") is None
    assert parse.owner_from_link("https://m.vk.ru/club42") == -42
    # Имя отправителя с запятой без ссылки
    page_msg = fake_archive.page(["Профиль", "Сообщения", "Чат"], fake_archive.msg(
        500, "ООО «Рога, копыта», 5 мар 2016 в 18:00:00", "Привет", ""), 2)
    msgs = parse.messages_page(page_msg)
    assert msgs[0]["from_name"] == "ООО «Рога, копыта»" and msgs[0]["date"] == _ts(2016, 3, 5, 18, 0, 0)
    # Обратный порядок атрибутов в <img> и одинарные кавычки
    photo_html = fake_archive.page(["Профиль", "Фото"], f"""<div class='item'>
      <div class='item__main'><a href='https://vk.ru/photo1001_77'><img alt='1001_77' src='{fake_archive.PHOTO_URL}'></a></div>
      <div class='item__main'>Подпись</div>
      <div class='item__main'><a href='https://vk.ru/photo1001_77'>vk.ru/photo1001_77</a></div>
    </div>""", 2)
    photos = parse.photos_page(photo_html)
    assert len(photos) == 1 and photos[0]["key"] == "1001_77" and photos[0]["text"] == "Подпись"
    # Стена с переносом строки и вложенными <div> внутри текста записи
    wall_html = fake_archive.page(["Профиль", "Стена"], """<div class="item">
      <div class='item__main'><div>
        <div>Вложенный блок</div>
        Текст записи
        <div class="kludges"><div class="attachment">
          <div class="attachment__description">Фотография</div>
          <a class='attachment__link' href='https://vk.com/photo1001_9002'>https://vk.com/photo1001_9002</a>
        </div></div>
      </div></div>
      <div class='item__main'><div class='clear_fix'><a href="https://vk.com/wall1001_55" class="post__link fl_l">link</a></div></div>
      <div class='item__tertiary'><span>You 7 May 2014 at 10:34</span></div>
    </div>""", 1)
    posts = parse.wall_page(wall_html)
    assert len(posts) == 1 and posts[0]["id"] == 55 and posts[0]["out"]
    assert "Текст записи" in posts[0]["text"] and len(posts[0]["attachments"]) == 1
    # Музыка с дефисом и без длительности
    audio_html = '<div class="audio__title">Исполнитель - Трек</div>'
    assert parse.audios_page(audio_html) == [{"artist": "Исполнитель", "title": "Трек", "duration": ""}]


def test_archive_zip_prefix_prefers_shallow_root_and_ignores_macosx(tmp_path):
    import zipfile
    from vkbackup.archive import is_vk_archive_zip

    zpath = tmp_path / "weird.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        # Вложенный index.html и мусор __MACOSX идут раньше корня архива
        z.writestr("__MACOSX/._index.html", b"junk")
        z.writestr("Archive/photos/index.html", b"sub")
        z.writestr("Archive/index.html", fake_archive.files()["index.html"].encode("cp1251"))
        z.writestr("Archive/photos/photo-albums.html", fake_archive.files()["photos/photo-albums.html"].encode("cp1251"))
    assert is_vk_archive_zip(zpath)
    with Archive(zpath) as a:
        assert a.exists("photos/photo-albums.html")
        assert a.owner_id() == fake_archive.OWNER_ID


def test_protocol_relative_urls_and_skipped_media_hosts():
    assert parse.normalize_url(" //sun9-1.userapi.com/a.jpg ") == "https://sun9-1.userapi.com/a.jpg"
    assert parse.is_file_url("//sun9-1.userapi.com/a.jpg")
    assert parse.non_cdn_media_host("https://sun9-1.userapi.com/a.jpg") is None
    assert parse.non_cdn_media_host("https://vk.com/photo1_2") is None
    assert parse.non_cdn_media_host("https://vk.ru/doc1_2") is None
    assert parse.non_cdn_media_host("https://m.vk.com/video1_2") is None
    assert parse.non_cdn_media_host("https://vk.com/wall1_2") is None
    assert parse.non_cdn_media_host("https://vk.com/id1") is None
    assert parse.non_cdn_media_host("https://vk.com/club1") is None
    assert parse.non_cdn_media_host("https://vk.me/short") is None
    assert parse.non_cdn_media_host("https://pp.vk.me/c123/a.jpg") == "pp.vk.me"
    assert parse.non_cdn_media_host("//legacy-cdn.example/x.png") == "legacy-cdn.example"

    skipped: dict[str, int] = {}
    info_html = fake_archive.page(["Профиль"], """
      <div class="item"><div class="item__tertiary">Фотография</div>
      <img src="//sun9-12.userapi.com/ava.jpg"></div>
    """, 1)
    assert parse.page_info(info_html, skipped=skipped)["avatar_url"] == "https://sun9-12.userapi.com/ava.jpg"

    photo_html = fake_archive.page(["Фото"], """
      <div class="item">
        <div class="item__main"><a href="https://vk.com/photo1_1"><img src="//sun9-1.userapi.com/p1.jpg" alt="1_1"></a></div>
      </div>
      <div class="item">
        <div class="item__main"><a href="https://vk.com/photo1_2"><img src="//pp.vk.me/c1/p2.jpg" alt="1_2"></a></div>
      </div>
    """, 2)
    photos = parse.photos_page(photo_html, skipped=skipped)
    assert photos[0]["url"] == "https://sun9-1.userapi.com/p1.jpg"
    assert photos[1]["url"] is None

    video_html = fake_archive.page(["Видео"], """
      <div class="item">
        <div class="item__main"><a href="https://vk.com/video1_9">
          <div class="video-thumb__image" style="background-image: url( ' //iv.okcdn.ru/getVideoPreview?id=9 ' );"></div>
        </a></div>
      </div>
      <div class="item">
        <div class="item__main"><a href="https://vk.com/video1_10">
          <div class="video-thumb__image" style="background-image: url( https://legacy-vid.example/t.jpg );"></div>
        </a></div>
      </div>
    """, 2)
    videos = parse.videos_page(video_html, skipped=skipped)
    assert videos[0]["thumb_url"] == "https://iv.okcdn.ru/getVideoPreview?id=9"
    assert videos[1]["thumb_url"] is None

    # Ссылки «Ссылка» (example.org) и страницы vk.com/doc не считаются потерянными CDN
    msg_html = fake_archive.page(["Сообщения"], fake_archive.msg(
        901, "Вы, 1 янв 2020 в 10:00:00", "",
        fake_archive.att("Фотография", "//pp.vk.me/c2/m.jpg")
        + fake_archive.att("Файл", "https://vk.com/doc1_5")
        + fake_archive.att("Ссылка", "https://example.org/news"),
    ), 2)
    msgs = parse.messages_page(msg_html, skipped=skipped)
    assert msgs[0]["attachments"][0]["link"] == "https://pp.vk.me/c2/m.jpg"
    assert skipped == {"pp.vk.me": 2, "legacy-vid.example": 1}
