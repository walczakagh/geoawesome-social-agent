import random
from datetime import datetime, timezone

import pytest

from agent import publish, review

CFG = {"timezone": "Europe/Warsaw", "slots": ["16:00", "20:00"], "min_lead_minutes": 30,
       "facebook_page_id": "PAGE", "networks": ["facebook", "instagram"], "max_attempts": 3}


def issue_body(checked=(False, False), caption2="Second caption.\n\nRead more: https://x/2"):
    results = []
    for n, cap in ((1, "First caption.\n\nRead more: https://x/1"), (2, caption2)):
        results.append({
            "item": {"title": f"Post {n}", "link": f"https://x/{n}", "source_name": "NASA",
                     "licence": "reuse", "square_path": f"drafts/images/2026-10-18-{n}-post.jpg",
                     "image_note": "square crop"},
            "score": 8, "why": "", "problems": {},
            "draft": {"worth_posting": True, "caption": cap, "x": "x", "alt_text": f"Alt {n}."}})
    body = review.render(results, "2026-10-18")
    for n, c in enumerate(checked, 1):
        if c:
            marker = f"<!-- post:2026-10-18-{n}-post -->\n- [ ]"
            body = body.replace(marker, marker[:-3] + "[x]")
    return body


def test_render_and_parse_round_trip(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    posts = publish.parse_issue(issue_body((True, False)))
    assert list(posts) == ["2026-10-18-1-post", "2026-10-18-2-post"]
    p1 = posts["2026-10-18-1-post"]
    assert p1["checked"] and p1["title"] == "Post 1"
    assert p1["caption"] == "First caption.\n\nRead more: https://x/1"
    assert p1["image_url"].endswith("drafts/images/2026-10-18-1-post.jpg")
    assert p1["alt_text"] == "Alt 1."
    assert not posts["2026-10-18-2-post"]["checked"]


def test_next_slot_skips_taken_and_too_soon():
    now = datetime(2026, 10, 18, 13, 45, tzinfo=timezone.utc)   # 15:45 Warsaw (CEST)
    s1 = publish.next_slot(now, set(), CFG)                     # 16:00 is < 30 min away
    assert s1 == datetime(2026, 10, 18, 18, 0, tzinfo=timezone.utc)   # 20:00 Warsaw
    s2 = publish.next_slot(now, {s1.isoformat()}, CFG)
    assert s2 == datetime(2026, 10, 19, 14, 0, tzinfo=timezone.utc)   # next day 16:00


def test_slots_follow_winter_time():
    now = datetime(2026, 10, 26, 8, 0, tzinfo=timezone.utc)     # after the switch to CET
    assert publish.next_slot(now, set(), CFG).hour == 15        # 16:00 Warsaw = 15:00 UTC


def test_enqueue_and_cancel():
    now = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {}
    queued, cancelled = publish.enqueue(9, issue_body((True, True)), now, CFG, queue, pub)
    assert len(queue) == 2 and len(queued) == 2 and not cancelled
    assert queue[0]["slot"] != queue[1]["slot"]
    again, _ = publish.enqueue(9, issue_body((True, True)), now, CFG, queue, pub)
    assert again == [] and len(queue) == 2                       # no double queueing
    _, cancelled = publish.enqueue(9, issue_body((True, False)), now, CFG, queue, pub)
    assert [q["post_id"] for q in queue] == ["2026-10-18-1-post"] and len(cancelled) == 1


class FakeGH:
    def __init__(self, body):
        self.body, self.comments = body, []

    def issue_body(self, n):
        return self.body

    def comment(self, n, text):
        self.comments.append(text)


class FakeMeta:
    def __init__(self, fail_ig=0):
        self.calls, self.fail_ig = [], fail_ig

    def facebook_photo(self, page, url, cap):
        self.calls.append(("fb", cap))
        return "https://www.facebook.com/1_2"

    def instagram_photo(self, ig, url, cap, alt):
        self.calls.append(("ig", cap, alt))
        if self.fail_ig:
            self.fail_ig -= 1
            raise publish.MetaError("OAuthException 190: token expired")
        return "https://www.instagram.com/p/abc/"


def test_run_due_uses_edited_caption_and_retries_failed_network():
    now = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {}
    publish.enqueue(9, issue_body((True, False)), now, CFG, queue, pub)
    later = datetime.fromisoformat(queue[0]["slot"])
    edited = issue_body((True, False)).replace("First caption.", "Edited caption.")
    gh, meta = FakeGH(edited), FakeMeta(fail_ig=1)
    publish.run_due(later, CFG, queue, pub, gh, meta, "IG")
    assert meta.calls[0] == ("fb", "Edited caption.\n\nRead more: https://x/1")
    assert "facebook" in pub["2026-10-18-1-post"] and "instagram" not in pub["2026-10-18-1-post"]
    assert len(queue) == 1 and "will retry" in gh.comments[0]
    publish.run_due(later, CFG, queue, pub, gh, meta, "IG")     # next hour
    assert [c[0] for c in meta.calls] == ["fb", "ig", "ig"]      # Facebook not posted twice
    assert pub["2026-10-18-1-post"]["done"] and queue == []


def test_unticked_before_slot_is_not_published():
    now = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {}
    publish.enqueue(9, issue_body((True, False)), now, CFG, queue, pub)
    later = datetime.fromisoformat(queue[0]["slot"])
    meta = FakeMeta()
    publish.run_due(later, CFG, queue, pub, FakeGH(issue_body((False, False))), meta, "IG")
    assert meta.calls == [] and queue == []


class Resp:
    def __init__(self, data):
        self.data, self.status_code = data, 200

    def json(self):
        return self.data


class FakeHTTP:
    """Replays Graph API answers in order and records requests."""
    def __init__(self, answers):
        self.answers, self.seen = list(answers), []

    def get(self, url, params=None, timeout=None):
        self.seen.append(("GET", url, params))
        return Resp(self.answers.pop(0))

    def post(self, url, data=None, timeout=None):
        self.seen.append(("POST", url, data))
        return Resp(self.answers.pop(0))


def test_meta_instagram_flow_and_alt_text_fallback():
    http = FakeHTTP([
        {"error": {"type": "OAuthException", "code": 100, "message": "Invalid parameter alt_text"}},
        {"id": "C1"}, {"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"},
        {"id": "M1"}, {"permalink": "https://www.instagram.com/p/xyz/"}])
    m = publish.Meta("TOKEN", "v26.0", http=http, sleep=lambda s: None)
    assert m.instagram_photo("IG", "https://img", "cap", "alt") == "https://www.instagram.com/p/xyz/"
    assert "alt_text" in http.seen[0][2] and "alt_text" not in http.seen[1][2]
    assert http.seen[4][1].endswith("/IG/media_publish") and http.seen[4][2]["creation_id"] == "C1"


def test_meta_error_is_raised():
    http = FakeHTTP([{"error": {"type": "OAuthException", "code": 190, "message": "expired"}}])
    with pytest.raises(publish.MetaError, match="190"):
        publish.Meta("T", "v26.0", http=http).facebook_photo("P", "u", "c")


def test_failed_post_is_not_requeued_every_hour():
    now = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {"2026-10-18-1-post": {"attempts": {"instagram": 3}, "facebook": "u"}}
    queued, _ = publish.enqueue(9, issue_body((True, False)), now, CFG, queue, pub)
    assert queued == [] and queue == []


def test_jitter_gives_random_minutes_but_keeps_one_post_per_slot():
    import random
    cfg = {**CFG, "jitter_minutes": 40}
    now = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {}
    publish.enqueue(9, issue_body((True, True)), now, cfg, queue, pub, rng=random.Random(1))
    bases = [datetime.fromisoformat(q["base"]) for q in queue]
    slots = [datetime.fromisoformat(q["slot"]) for q in queue]
    assert bases[0] != bases[1]                                  # still two different slots
    for b, s in zip(bases, slots):
        assert abs((s - b).total_seconds()) <= 40 * 60 and s.second == 0
    assert any(s.minute != 0 for s in slots)


def test_jitter_never_earlier_than_lead_time():
    import random
    cfg = {**CFG, "jitter_minutes": 40}
    now = datetime(2026, 10, 18, 13, 15, tzinfo=timezone.utc)   # 15:15 Warsaw, 16:00 slot is 45 min away
    for seed in range(30):
        base = publish.next_slot(now, set(), cfg)
        t = publish.jittered(base, now, cfg, random.Random(seed))
        assert t >= now + publish.timedelta(minutes=30)


def test_window_slots_pick_random_time_inside_window():
    import random
    cfg = {**CFG, "slots": [["06:00", "10:00"], ["16:00", "20:00"]]}
    now = datetime(2026, 10, 17, 12, 0, tzinfo=timezone.utc)      # Sat 14:00 Warsaw
    queue, pub = [], {}
    publish.enqueue(9, issue_body((True, True)), now, cfg, queue, pub, rng=random.Random(3))
    local = [datetime.fromisoformat(q["slot"]).astimezone(publish.ZoneInfo("Europe/Warsaw"))
             for q in queue]
    assert local[0].date().day == 17 and 16 <= local[0].hour < 20     # today's afternoon window
    assert local[1].date().day == 18 and 6 <= local[1].hour < 10      # tomorrow morning window
    for t in local:
        assert t.second == 0


def test_window_already_open_starts_after_lead_time():
    import random
    cfg = {**CFG, "slots": [["16:00", "20:00"]]}
    now = datetime(2026, 10, 17, 16, 30, tzinfo=timezone.utc)     # 18:30 Warsaw, inside window
    for seed in range(20):
        base = publish.next_slot(now, set(), cfg)
        t = publish.jittered(base, now, cfg, random.Random(seed))
        assert now + publish.timedelta(minutes=30) <= t <= datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc)
    late = datetime(2026, 10, 17, 17, 45, tzinfo=timezone.utc)    # 19:45: too late for today
    assert publish.next_slot(late, set(), cfg).day == 18


def test_windows_fill_in_time_order_whatever_the_list_order():
    import random
    cfg = {**CFG, "slots": [["06:00", "10:00"], ["16:00", "21:00"], ["11:00", "15:00"]]}
    now = datetime(2026, 10, 18, 4, 0, tzinfo=timezone.utc)     # 06:00 Warsaw
    b1 = publish.next_slot(now, set(), cfg)
    b2 = publish.next_slot(now, {b1.isoformat()}, cfg)
    b3 = publish.next_slot(now, {b1.isoformat(), b2.isoformat()}, cfg)
    assert [b.astimezone(publish.ZoneInfo("Europe/Warsaw")).hour for b in (b1, b2, b3)] == [6, 11, 16]


def variant_body(checked=True):
    d = {"worth_posting": True, "alt_text": "Alt.",
         "facebook": "FB hook.\n\nRead more: https://x/1", "instagram": "IG hook.\n\nFull story: https://x/1",
         "youtube": "YT hook.\n\nLearn more: https://x/1", "x": "X hook.\nhttps://x/1"}
    r = {"item": {"title": "Post 1", "link": "https://x/1", "source_name": "NASA", "licence": "reuse",
                  "square_path": "drafts/images/2026-10-18-1-post.jpg", "image_note": "square crop"},
         "score": 8, "why": "", "problems": {}, "draft": d}
    body = review.render([r], "2026-10-18")
    return body.replace("- [ ]", "- [x]", 1) if checked else body


def test_each_platform_gets_its_own_text_and_reminder_mentions_owner(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    p = publish.parse_issue(variant_body())["2026-10-18-1-post"]
    assert p["texts"] == {"facebook": "FB hook.\n\nRead more: https://x/1",
                          "instagram": "IG hook.\n\nFull story: https://x/1",
                          "youtube": "YT hook.\n\nLearn more: https://x/1", "x": "X hook.\nhttps://x/1"}
    cfg = {**CFG, "manual": ["youtube", "x"], "youtube_channel_id": "UC123"}
    now = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {}
    publish.enqueue(9, variant_body(), now, cfg, queue, pub)
    gh, meta = FakeGH(variant_body()), FakeMeta()
    publish.run_due(datetime.fromisoformat(queue[0]["slot"]), cfg, queue, pub, gh, meta, "IG",
                    owner="walczakagh")
    assert meta.calls[0][1].startswith("FB hook.") and meta.calls[1][1].startswith("IG hook.")
    c = gh.comments[-1]
    assert "@walczakagh" in c and "YT hook." in c and "X hook." in c
    assert "youtube.com/channel/UC123/posts" in c and "publish.buffer.com" in c


def test_older_issue_with_one_shared_box_still_works():
    old = ("## 1. Old post\n\n<!-- post:2026-10-17-1-old -->\n- [x] **Publish on Facebook + Instagram**\n\n"
           "[Download square image](https://raw/img.jpg) · square crop\n\n"
           "**Facebook · Instagram · YouTube Community**\n\n```text\nShared caption.\n```\n\n"
           "**X**\n\n```text\nX text.\n```\n")
    t = publish.parse_issue(old)["2026-10-17-1-old"]["texts"]
    assert t["facebook"] == t["instagram"] == t["youtube"] == "Shared caption." and t["x"] == "X text."


# ---------------------------------------------------------------- replacement images

REPLACED = """## 3. An Inverted Earth You Can Explore

<!-- post:2026-11-16-8-inverted -->
- [x] **Publish on Facebook + Instagram**

<img width="1318" height="1320" alt="Screenshot" src="https://github.com/user-attachments/assets/2f67a2cd" />

[Download replacement image](https://github.com/user-attachments/assets/2f67a2cd)

**Facebook**

```text
Swap Earth's land and oceans.
```

**Alt text:** A view from Atlantis.

---
"""


def test_replacement_image_is_found_and_converted():
    p = publish.parse_issue(REPLACED)["2026-11-16-8-inverted"]
    assert p["image_url"] == "https://github.com/user-attachments/assets/2f67a2cd"
    assert publish.needs_conversion(p["image_url"])
    assert not publish.needs_conversion("https://raw.githubusercontent.com/a/b/main/drafts/images/x.jpg")
    calls = []
    fake = lambda pid, url: calls.append(url) or f"https://raw/{pid}-r1.jpg"
    queue, now = [], datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc)
    queued, _ = publish.enqueue(49, REPLACED, now, CFG, queue, {}, localise=fake)
    assert "⚠️" not in queued[0] and calls == [p["image_url"]]
    assert queue[0]["image_url"] == "https://raw/2026-11-16-8-inverted-r1.jpg"
    # a second edit with the same image does not convert again
    publish.enqueue(49, REPLACED, now, CFG, queue, {}, localise=fake)
    assert len(calls) == 1


def test_image_swapped_after_queueing():
    queue, now = [], datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc)
    body = REPLACED.replace("2f67a2cd", "first")
    publish.enqueue(49, body, now, CFG, queue, {}, localise=lambda pid, u: "https://raw/1.jpg")
    lines, _ = publish.enqueue(49, REPLACED, now, CFG, queue, {},
                               localise=lambda pid, u: "https://raw/2.jpg")
    assert queue[0]["image_url"] == "https://raw/2.jpg" and "new image" in lines[0]


def test_problem_reported_on_edit_only():
    body = REPLACED.replace("<img", "<span").replace("[Download replacement image]", "[nothing]")
    now = datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc)
    lines, _ = publish.enqueue(49, body, now, CFG, [], {})
    assert "no image found" in lines[0]
    assert publish.enqueue(49, body, now, CFG, [], {}, warn=False) == ([], [])


def test_localise_image_makes_square_jpeg(tmp_path, monkeypatch):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (1318, 1320), (10, 20, 30, 255)).save(buf, "PNG")

    class R:
        status_code, content = 200, buf.getvalue()
        def raise_for_status(self): pass

    class H:
        def get(self, *a, **k): return R()

    monkeypatch.setattr(publish, "ROOT", tmp_path)
    url = publish.localise_image("2026-11-16-8-inverted", "https://github.com/user-attachments/assets/x", http=H())
    assert url.startswith("drafts/images/2026-11-16-8-inverted-r") and url.endswith(".jpg")
    im = Image.open(tmp_path / url)
    assert im.format == "JPEG" and im.size == (1080, 1080)


# ---------------------------------------------------------------- in-place image replacement


def test_in_place_image_replacement_is_detected_and_repushed(tmp_path, monkeypatch):
    """A file dropped onto drafts/images/<same name>.jpg (e.g. GitHub's web
    "Add files via upload") never changes the issue's download-link text, so
    this is the one replacement path enqueue()'s URL-text comparison cannot
    see. run_due() must notice anyway by re-hashing the file's own bytes."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(publish, "ROOT", tmp_path)
    img_dir = tmp_path / "drafts" / "images"
    img_dir.mkdir(parents=True)
    square = img_dir / "2026-10-18-1-post.jpg"
    square.write_bytes(b"original bytes")

    now = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {}
    publish.enqueue(9, issue_body((True, False)), now, CFG, queue, pub)
    later = datetime.fromisoformat(queue[0]["slot"])
    gh = FakeGH(issue_body((True, False)))

    class FailingMeta:
        def __init__(self):
            self.urls = []

        def facebook_photo(self, page, url, cap):
            self.urls.append(url)
            raise publish.MetaError("simulated, keep retrying")

        def instagram_photo(self, ig, url, cap, alt):
            self.urls.append(url)
            raise publish.MetaError("simulated, keep retrying")

    meta = FailingMeta()
    pushes = []
    publish.run_due(later, CFG, queue, pub, gh, meta, "IG", push=lambda: pushes.append(1))
    first_url = meta.urls[0]
    assert "-r" in first_url and first_url.endswith(".jpg")
    assert pushes == [1]                        # a new image: pushed once before posting

    publish.run_due(later, CFG, queue, pub, gh, meta, "IG", push=lambda: pushes.append(1))
    assert meta.urls[-1] == first_url            # unchanged bytes: same content-hashed URL reused
    assert pushes == [1]                         # no new push needed

    square.write_bytes(b"replaced bytes")        # in-place swap, same filename, issue untouched
    publish.run_due(later, CFG, queue, pub, gh, meta, "IG", push=lambda: pushes.append(1))
    assert meta.urls[-1] != first_url            # a freshly hashed URL is posted instead
    assert pushes == [1, 1]                      # the new bytes are pushed again before posting


# ---- slot order and weekday slots (20 Nov 2026)

def test_best_first_takes_evening_before_morning_on_the_same_day():
    cfg = {**CFG, "slots": [["16:00", "19:00"], ["11:00", "15:00"], ["06:00", "10:00"]],
           "slot_order": "best_first"}
    now = datetime(2026, 11, 23, 5, 0, tzinfo=timezone.utc)      # Mon 06:00 Warsaw
    tz = publish.ZoneInfo("Europe/Warsaw")
    b1 = publish.next_slot(now, set(), cfg)
    b2 = publish.next_slot(now, {b1.isoformat()}, cfg)
    b3 = publish.next_slot(now, {b1.isoformat(), b2.isoformat()}, cfg)
    hours = [b.astimezone(tz).strftime("%a %H") for b in (b1, b2, b3)]
    assert hours == ["Mon 16", "Mon 11", "Mon 06"]


def test_time_order_is_still_the_default():
    cfg = {**CFG, "slots": [["16:00", "19:00"], ["06:00", "10:00"]]}
    now = datetime(2026, 11, 23, 4, 0, tzinfo=timezone.utc)      # Mon 05:00 Warsaw
    b = publish.next_slot(now, set(), cfg)
    assert b.astimezone(publish.ZoneInfo("Europe/Warsaw")).hour == 6


def test_weekday_slots_replace_the_slots_on_that_day():
    cfg = {**CFG, "slots": [["16:00", "19:00"], ["11:00", "15:00"]],
           "slot_order": "best_first", "weekday_slots": {"fri": [["16:00", "19:00"]]}}
    now = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)      # Fri 07:00 Warsaw
    tz = publish.ZoneInfo("Europe/Warsaw")
    b1 = publish.next_slot(now, set(), cfg)
    b2 = publish.next_slot(now, {b1.isoformat()}, cfg)
    assert b1.astimezone(tz).strftime("%a %H") == "Fri 16"
    assert b2.astimezone(tz).strftime("%a %H") == "Sat 16"       # no Friday midday slot


def test_jitter_stays_inside_a_weekday_window():
    cfg = {**CFG, "slots": [["11:00", "15:00"]], "slot_order": "best_first",
           "weekday_slots": {"fri": [["16:00", "19:00"]]}}
    now = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)      # Fri 07:00 Warsaw
    tz = publish.ZoneInfo("Europe/Warsaw")
    for seed in range(20):
        base = publish.next_slot(now, set(), cfg)
        t = publish.jittered(base, now, cfg, random.Random(seed)).astimezone(tz)
        assert t.weekday() == 4
        assert (16, 0) <= (t.hour, t.minute) <= (19, 0)


def test_repo_config_drops_youtube_from_manual_steps():
    cfg = publish.load_cfg()
    assert cfg["manual"] == ["x"]
    post = {"texts": {"youtube": "YT", "x": "X hook.\nhttps://x/1"}, "image_url": "https://img"}
    c = publish.manual_steps(post, cfg, "me")
    assert "YouTube" not in c and "publish.buffer.com" in c


def test_issue_without_youtube_box_still_parses():
    item = {"title": "Atacama", "link": "https://x/1", "source_name": "NASA",
            "square_path": "drafts/images/2026-11-20-1-atacama.jpg", "image_note": "crop"}
    draft = {"facebook": "FB hook.\n\nRead more: https://x/1", "instagram": "IG hook.\n\nLearn more: https://x/1",
             "x": "X hook.\nhttps://x/1", "what_it_shows": "", "alt_text": "Desert."}
    body = review.render([{"item": item, "draft": draft, "problems": {}, "score": 8, "why": "w"}], "2026-11-20")
    assert "YouTube Community" not in body
    p = publish.parse_issue(body)["2026-11-20-1-atacama"]
    assert p["texts"]["facebook"].startswith("FB hook") and p["texts"]["x"].startswith("X hook")
    assert p["texts"]["instagram"].startswith("IG hook")


# ---------------------------------------------------------------- carousels

def carousel_body(marker=True, slides=("a1", "b2", "c3"), checked=True):
    box = "x" if checked else " "
    imgs = "\n".join(f'<img width="1080" src="https://github.com/user-attachments/assets/{s}" />' for s in slides)
    return ("## 1. Quiz\n\n<!-- post:2026-12-03-1-quiz -->\n"
            f"- [{box}] **Publish on Facebook + Instagram**\n\n"
            "[Download square image](https://raw.githubusercontent.com/o/r/main/drafts/images/q.jpg)\n\n"
            + ("Carousel: slides in order\n\n" if marker else "") + imgs + "\n\n"
            "**Facebook**\n\n```text\nFB hook.\n\nRead more: https://x/1\n```\n\n"
            "**Instagram**\n\n```text\nIG hook.\n\nSee all slides, link in bio.\n```\n\n"
            "**Alt text:** A quiz.\n\n---\n")


def test_carousel_needs_marker_and_two_slides():
    pid = "2026-12-03-1-quiz"
    p = publish.parse_issue(carousel_body())[pid]
    assert p["image_urls"] == [f"https://github.com/user-attachments/assets/{s}" for s in ("a1", "b2", "c3")]
    # two images without the marker stay a single image (an old replacement must not become a carousel)
    assert publish.parse_issue(carousel_body(marker=False))[pid]["image_urls"] == []
    # one slide is not a carousel
    assert publish.parse_issue(carousel_body(slides=("a1",)))[pid]["image_urls"] == []
    # the word in a caption box does not switch the mode on
    body = carousel_body(marker=False).replace("FB hook.", "Carousel of maps.")
    assert publish.parse_issue(body)[pid]["image_urls"] == []
    # at most ten slides
    many = tuple(f"s{i}" for i in range(14))
    assert len(publish.parse_issue(carousel_body(slides=many))[pid]["image_urls"]) == 10


def test_localise_slide_keeps_shape_and_pads_out_of_range(tmp_path, monkeypatch):
    import io
    from PIL import Image

    def fake(size):
        buf = io.BytesIO()
        Image.new("RGB", size, (10, 20, 30)).save(buf, "PNG")

        class R:
            status_code, content = 200, buf.getvalue()
            def raise_for_status(self): pass

        class H:
            def get(self, *a, **k): return R()
        return H()

    monkeypatch.setattr(publish, "ROOT", tmp_path)
    url = publish.localise_slide("p", 0, "https://github.com/user-attachments/assets/x", http=fake((1080, 1350)))
    assert "-c1-r" in url and Image.open(tmp_path / url).size == (1080, 1350)       # kept as it was
    url = publish.localise_slide("p", 1, "https://github.com/user-attachments/assets/y", http=fake((500, 1200)))
    assert Image.open(tmp_path / url).size == (500, 625)                            # padded to 4:5
    url = publish.localise_slide("p", 2, "https://github.com/user-attachments/assets/z", http=fake((3000, 1000)))
    assert Image.open(tmp_path / url).size[0] == 1440                               # scaled down


def test_enqueue_and_publish_a_carousel():
    now = datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc)
    queue, pub = [], {}
    seen = []
    slides = lambda pid, urls: seen.append(list(urls)) or [f"https://raw/{pid}-c{i}.jpg" for i in range(len(urls))]
    queued, _ = publish.enqueue(9, carousel_body(), now, CFG, queue, pub, localise_slides=slides)
    assert "carousel, 3 slides" in queued[0] and len(seen) == 1
    assert queue[0]["image_urls"] == [f"https://raw/2026-12-03-1-quiz-c{i}.jpg" for i in range(3)]
    publish.enqueue(9, carousel_body(), now, CFG, queue, pub, localise_slides=slides)
    assert len(seen) == 1                                                            # not converted twice
    lines, _ = publish.enqueue(9, carousel_body(slides=("a1", "b2")), now, CFG, queue, pub, localise_slides=slides)
    assert "slides updated (2)" in lines[0] and len(queue[0]["image_urls"]) == 2

    class CarouselMeta(FakeMeta):
        def facebook_album(self, page, urls, cap):
            self.calls.append(("fb-album", urls, cap))
            return "https://www.facebook.com/1_3"

        def instagram_carousel(self, ig, urls, cap):
            self.calls.append(("ig-carousel", urls, cap))
            return "https://www.instagram.com/p/car/"

    meta, gh = CarouselMeta(), FakeGH(carousel_body(slides=("a1", "b2")))
    publish.run_due(datetime.fromisoformat(queue[0]["slot"]), CFG, queue, pub, gh, meta, "IG")
    assert [c[0] for c in meta.calls] == ["fb-album", "ig-carousel"]
    assert meta.calls[0][1] == meta.calls[1][1] and len(meta.calls[0][1]) == 2
    assert meta.calls[1][2].endswith("link in bio.") and not queue
    assert pub["2026-12-03-1-quiz"]["instagram"] == "https://www.instagram.com/p/car/"


def test_meta_instagram_carousel_flow():
    http = FakeHTTP([{"id": "K1"}, {"status_code": "FINISHED"}, {"id": "K2"}, {"status_code": "IN_PROGRESS"},
                     {"status_code": "FINISHED"}, {"id": "C1"}, {"status_code": "FINISHED"}, {"id": "M1"},
                     {"permalink": "https://www.instagram.com/p/car/"}])
    m = publish.Meta("T", "v26.0", http=http, sleep=lambda s: None)
    assert m.instagram_carousel("IG", ["https://a", "https://b"], "cap") == "https://www.instagram.com/p/car/"
    posts = [s for s in http.seen if s[0] == "POST"]
    assert posts[0][2]["is_carousel_item"] == "true" and posts[1][2]["image_url"] == "https://b"
    assert posts[2][2]["media_type"] == "CAROUSEL" and posts[2][2]["children"] == "K1,K2"
    assert posts[3][1].endswith("/IG/media_publish") and posts[3][2]["creation_id"] == "C1"


def test_meta_facebook_album_flow():
    http = FakeHTTP([{"id": "P1"}, {"id": "P2"}, {"id": "PAGE_99"}])
    m = publish.Meta("T", "v26.0", http=http)
    assert m.facebook_album("PAGE", ["https://a", "https://b"], "cap") == "https://www.facebook.com/PAGE_99"
    assert http.seen[0][2]["published"] == "false"
    feed = http.seen[2]
    assert feed[1].endswith("/PAGE/feed") and feed[2]["message"] == "cap"
    assert feed[2]["attached_media[0]"] == '{"media_fbid": "P1"}' and "attached_media[1]" in feed[2]
