"""Shorts: nothing publishes without approval. Speech, Claude, ffmpeg and YouTube are stubbed."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from service_upload import limits, media, reframe, shortrender, shorts, suggest, web, web_shorts
from service_upload import shorts_store as st
from service_upload.pipeline import run_once
from service_upload.state import StateStore
from service_upload.transcribe import Word
from tests.test_pipeline import SUNDAY, Harness

VERTICAL = media.Probe(30.0, 1080, 1920, True)
WORDS = [Word(100.0 + i, 100.8 + i, "hope." if i % 10 == 9 else "word") for i in range(60)]


class FakeUploader:
    def __init__(self):
        self.calls, self.error = [], None

    def upload(self, path, **kwargs):
        if self.error:
            raise self.error
        self.calls.append((path.read_bytes(), kwargs))
        return f"short{len(self.calls)}"


class Fakes:
    def __init__(self):
        self.uploader, self.renders, self.transcribed = FakeUploader(), [], 0

    def transcribe(self, *args):
        self.transcribed += 1
        return WORDS

    def render(self, job):
        self.renders.append(job)
        job.output.parent.mkdir(parents=True, exist_ok=True)
        job.output.write_bytes(f"video {job.start} {job.end} {job.framing}".encode())

    @property
    def deps(self):
        return shorts.Deps(
            transcribe=self.transcribe,
            suggest=lambda words, count, key: [suggest.Clip(100.0, 129.8, "Hope", "About hope.", "strong")],
            render=self.render,
            uploader_factory=lambda cfg: self.uploader,
        )


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    h = Harness(tmp_path)
    st.shorts_dir(h.cfg).mkdir(parents=True)
    st.media_dir(h.cfg).mkdir(parents=True)
    return h, Fakes()


def upload_service(h, name=SUNDAY):
    h.add(name)
    run_once(h.cfg, h.deps)
    run_once(h.cfg, h.deps)
    assert StateStore(h.cfg.paths.state_file).get(name)["stage"] == "done"


def with_key(cfg, **kw):
    st.save_settings(cfg, st.Settings(api_key="test-key", **kw))


def add_finished(cfg, data=b"finished short", name="Grace.mp4"):
    return shorts.add_finished(cfg, name, io.BytesIO(data), len(data), probe=lambda *a: VERTICAL)


def get(cfg, short_id):
    return st.load(cfg)["shorts"][short_id]


def approve(cfg, short_id):
    s = get(cfg, short_id)
    shorts.approve(cfg, short_id, s["title"], s["description"], s["sha256"])


# --- approval --------------------------------------------------------------


def test_nothing_publishes_without_approval(env):
    h, f = env
    short_id = add_finished(h.cfg)
    assert shorts.publish(h.cfg, f.deps) == 0
    assert f.uploader.calls == [] and get(h.cfg, short_id)["status"] == "draft"


def test_only_the_approved_short_publishes_unchanged_and_once(env):
    h, f = env
    first, second = add_finished(h.cfg), add_finished(h.cfg, b"another", "Two.mp4")
    shorts.approve(h.cfg, first, "My title", "Words", get(h.cfg, first)["sha256"])
    shorts.publish(h.cfg, f.deps)
    shorts.publish(h.cfg, f.deps)
    [(sent, kwargs)] = f.uploader.calls
    assert sent == b"finished short" and kwargs["title"] == "My title"
    assert get(h.cfg, first)["status"] == "published" and get(h.cfg, second)["status"] == "draft"


def test_approval_is_for_the_file_that_was_watched(env):
    h, f = env
    short_id = add_finished(h.cfg)
    with pytest.raises(shorts.ShortError, match="watch it again"):
        shorts.approve(h.cfg, short_id, "T", "", "some-other-version")
    approve(h.cfg, short_id)
    shorts.file_of(h.cfg, short_id).write_bytes(b"swapped")
    shorts.publish(h.cfg, f.deps)
    assert f.uploader.calls == [] and get(h.cfg, short_id)["status"] == "draft"


def test_cancelled_approval_does_not_publish(env):
    h, f = env
    short_id = add_finished(h.cfg)
    approve(h.cfg, short_id)
    shorts.unapprove(h.cfg, short_id)
    shorts.publish(h.cfg, f.deps)
    assert f.uploader.calls == []


def test_failed_upload_needs_approving_again(env):
    h, f = env
    short_id = add_finished(h.cfg)
    approve(h.cfg, short_id)
    f.uploader.error = RuntimeError("quota")
    assert shorts.publish(h.cfg, f.deps) == 1
    f.uploader.error = None
    shorts.publish(h.cfg, f.deps)
    assert f.uploader.calls == []
    assert get(h.cfg, short_id)["status"] == "draft" and "quota" in get(h.cfg, short_id)["error"]


def test_interrupted_upload_is_not_retried(env):
    h, f = env
    short_id = add_finished(h.cfg)
    approve(h.cfg, short_id)
    with st.edit(h.cfg) as data:
        data["shorts"][short_id]["status"] = "publishing"
    shorts.publish(h.cfg, f.deps)
    assert f.uploader.calls == [] and "may or may not" in get(h.cfg, short_id)["error"]


def test_shorts_count_toward_the_daily_limit_and_wait_for_it(env):
    h, f = env
    a, b = add_finished(h.cfg), add_finished(h.cfg, b"another", "Two.mp4")
    limits.set_override(h.cfg, 1)
    approve(h.cfg, a)
    approve(h.cfg, b)
    shorts.publish(h.cfg, f.deps)
    assert len(f.uploader.calls) == 1
    assert limits.uploads_left(h.cfg, StateStore(h.cfg.paths.state_file)) == 0
    assert get(h.cfg, b)["status"] == "approved"


# --- finished shorts -------------------------------------------------------


@pytest.mark.parametrize(
    "info, why",
    [(media.Probe(30, 1920, 1080, True), "not vertical"), (media.Probe(600, 1080, 1920, True), "at most")],
)
def test_add_finished_refuses(env, info, why):
    h, _ = env
    with pytest.raises(shorts.ShortError, match=why):
        shorts.add_finished(h.cfg, "x.mp4", io.BytesIO(b"abc"), 3, probe=lambda *a: info)
    assert list(st.shorts_dir(h.cfg).glob("*.mp4")) == []


def test_add_finished_refuses_duplicates(env):
    h, _ = env
    add_finished(h.cfg)
    with pytest.raises(shorts.ShortError, match="already"):
        add_finished(h.cfg)


def test_media_names_stay_inside_the_folder(env):
    h, _ = env
    assert media.clean_name("../../etc/My card!.png") == "My card_.png"
    assert media.find(h.cfg, "../state.json") is None
    with pytest.raises(media.MediaError):
        media.clean_name("run.sh")


# --- making drafts ---------------------------------------------------------


def test_new_services_get_drafts_older_ones_wait_for_the_button(env):
    h, f = env
    with_key(h.cfg)
    upload_service(h)  # before shorts were switched on
    with st.edit(h.cfg) as data:
        data["since"] += 3600
    shorts.make(h.cfg, f.deps)
    assert st.load(h.cfg)["shorts"] == {}

    shorts.request(h.cfg, SUNDAY)
    assert shorts.make(h.cfg, f.deps) == 0
    [(short_id, s)] = st.load(h.cfg)["shorts"].items()
    assert s["status"] == "draft" and s["title"] == "Hope" and "marplepres" in s["description"]
    assert shorts.file_of(h.cfg, short_id).is_file()
    assert f.renders[0].source == h.cfg.paths.watch_dir / SUNDAY
    assert f.uploader.calls == []


def test_uploads_after_switch_on_are_queued_once(env):
    h, f = env
    with_key(h.cfg)
    shorts.make(h.cfg, f.deps)
    upload_service(h)
    shorts.make(h.cfg, f.deps)
    shorts.make(h.cfg, f.deps)
    assert f.transcribed == 1 and len(st.load(h.cfg)["shorts"]) == 1


def test_without_a_key_nothing_is_made_but_the_queue_waits(env):
    h, f = env
    upload_service(h)
    shorts.request(h.cfg, SUNDAY)
    shorts.make(h.cfg, f.deps)
    assert f.transcribed == 0 and st.load(h.cfg)["jobs"][SUNDAY]["status"] == "queued"


def test_a_failing_recording_is_given_up_after_three_tries(env):
    h, f = env
    with_key(h.cfg)
    upload_service(h)
    shorts.request(h.cfg, SUNDAY)
    deps = f.deps
    deps.suggest = lambda *a: (_ for _ in ()).throw(suggest.SuggestError("no"))
    for _ in range(3):
        assert shorts.make(h.cfg, deps) == 1
    assert shorts.make(h.cfg, deps) == 0
    assert st.load(h.cfg)["jobs"][SUNDAY]["status"] == "failed"
    assert f.transcribed == 1  # the transcript is kept


def test_editing_renders_again_and_drops_nothing_published(env):
    h, f = env
    with_key(h.cfg)
    upload_service(h)
    shorts.request(h.cfg, SUNDAY)
    shorts.make(h.cfg, f.deps)
    [short_id] = st.load(h.cfg)["shorts"]
    old = get(h.cfg, short_id)["sha256"]
    shorts.adjust(h.cfg, short_id, 102.0, 131.0, "left", 0.1)
    with pytest.raises(shorts.ShortError):
        shorts.approve(h.cfg, short_id, "Hope", "", old)
    shorts.publish(h.cfg, f.deps)
    assert get(h.cfg, short_id)["status"] == "draft" and get(h.cfg, short_id)["sha256"] != old

    approve(h.cfg, short_id)
    shorts.publish(h.cfg, f.deps)
    shorts.request(h.cfg, SUNDAY)
    shorts.make(h.cfg, f.deps)
    statuses = sorted(s["status"] for s in st.load(h.cfg)["shorts"].values())
    assert statuses == ["draft", "published"]


def test_edit_during_a_render_is_rendered_again(env):
    h, f = env
    with_key(h.cfg)
    upload_service(h)
    shorts.request(h.cfg, SUNDAY)
    shorts.make(h.cfg, f.deps)
    [short_id] = st.load(h.cfg)["shorts"]
    shorts.adjust(h.cfg, short_id, 102.0, 131.0, "left", 0.0)

    def render_then_edit(job):
        f.render(job)
        shorts.adjust(h.cfg, short_id, 103.0, 131.0, "left", 0.0)

    deps = f.deps
    deps.render = render_then_edit
    shorts.publish(h.cfg, deps)
    assert get(h.cfg, short_id)["status"] == "render"


def test_the_shorts_job_reads_the_same_environment_file_as_the_dashboard():
    units = Path(__file__).parents[1] / "systemd"
    for unit in ("service-upload-web.service", "service-upload-shorts.service"):
        assert "EnvironmentFile=-/etc/service-upload/env" in (units / unit).read_text(encoding="utf-8")


# --- choosing clips, framing, captions -------------------------------------


def test_suggestions_are_snapped_to_words_and_filtered():
    raw = [
        {"start": 100.1, "end": 129.7, "title": "<Hope>", "description": "d", "reason": "r"},
        {"start": 110, "end": 140, "title": "overlaps", "description": "", "reason": ""},
        {"start": 140, "end": 145, "title": "too short", "description": "", "reason": ""},
        {"start": 900, "end": 930, "title": "not there", "description": "", "reason": ""},
    ]
    [clip] = suggest.usable(raw, WORDS, 3)
    assert (clip.start, clip.end, clip.title) == (100.0, 129.8, "Hope")


def test_suggest_sends_only_text_and_checks_the_stop_reason():
    sent = {}
    reply = SimpleNamespace(
        stop_reason="end_turn",
        content=[
            SimpleNamespace(
                type="text",
                text=json.dumps(
                    {"clips": [{"start": 100, "end": 129.8, "title": "T", "description": "", "reason": ""}]}
                ),
            )
        ],
    )

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            return reply

    def stream(**kwargs):
        sent.update(kwargs)
        return Stream()

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    assert [c.title for c in suggest.suggest(WORDS, 3, "key", client)] == ["T"]
    assert "[100.0-109.8]" in sent["messages"][0]["content"]
    reply.stop_reason = "refusal"
    with pytest.raises(suggest.SuggestError):
        suggest.suggest(WORDS, 3, "key", client)


def test_camera_holds_still_then_follows_and_jumps_on_a_cut():
    left, right = [reframe.Face(0.2, 0.1)], [reframe.Face(0.8, 0.1)]
    jitter = [[reframe.Face(0.2 + 0.01 * (i % 2), 0.1)] for i in range(8)]
    assert len(set(reframe.follow(jitter, set()))) == 1
    walked = reframe.follow([left] * 8 + [right] * 20, set())
    assert walked[0] == 0.2 and 0.2 < walked[10] < 0.8 and walked[-1] > 0.75
    assert reframe.follow([left] * 4 + [right] * 4, {4})[4] == 0.8
    assert reframe.follow([[]] * 4, set()) == [0.5] * 4


def test_the_shipped_face_model_loads():
    import numpy as np

    assert reframe.yunet()(np.zeros((540, 960, 3), np.uint8)) == []


def test_caption_text_cannot_inject_styling():
    ass = shortrender.captions([Word(1.0, 2.0, r"{\an8}hi")], 0.0, 5.0)
    assert r"{\an8}" not in ass and "(/an8)hi" in ass


def test_a_real_render(env, ffmpeg_exe, tmp_path):
    """Through ffmpeg: 16:9 in, a vertical clip with its ending card out."""
    import subprocess

    h, _ = env
    source = tmp_path / "in.mp4"
    cmd = [ffmpeg_exe, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=8"]
    cmd += ["-f", "lavfi", "-i", "sine=d=8", "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac"]
    subprocess.run([*cmd, str(source)], check=True)
    out = tmp_path / "out.mp4"
    job = shortrender.ShortJob(
        source=source,
        output=out,
        start=1.0,
        end=7.0,
        words=[Word(1.5, 2.0, "hello")],
        settings=h.cfg.render.__class__(preset="ultrafast"),
        card_title="Church",
        card_lines="Sundays",
        ffmpeg=ffmpeg_exe,
    )
    shortrender.render(job, detector=lambda frame: [reframe.Face(0.7, 0.1)])
    info = media.probe(out, ffmpeg_exe)
    assert (info.width, info.height, info.audio) == (1080, 1920, True)
    assert info.duration == pytest.approx(6.0 + shortrender.CARD_SECONDS, abs=0.3)


# --- dashboard -------------------------------------------------------------


class Server:
    def __init__(self, cfg, password):
        self.server = web.serve(cfg, "127.0.0.1", 0, password)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.password = password

    def request(self, path, data=None, headers=None):
        import base64

        headers = {"Accept": "application/json", "Sec-Fetch-Site": "same-origin", **(headers or {})}
        if self.password:
            headers["Authorization"] = "Basic " + base64.b64encode(f"u:{self.password}".encode()).decode()
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as ex:
            return ex.code, ex.read()

    def post(self, path, **form):
        return json.loads(self.request(path, urlencode(form).encode())[1])


@pytest.fixture
def serve(env, monkeypatch):
    started, servers = [], []
    monkeypatch.setattr(web_shorts, "start_unit", lambda unit: started.append(unit) or "")

    def make(password="pw"):
        servers.append(Server(env[0].cfg, password))
        return servers[-1], started

    yield make
    for s in servers:
        s.server.shutdown()


def test_dashboard_needs_a_password_to_change_anything(env, serve):
    h, _ = env
    short_id = add_finished(h.cfg)
    server, started = serve(password=None)
    r = server.post("/short", id=short_id, do="publish", title="T", sha=get(h.cfg, short_id)["sha256"])
    assert not r["ok"] and get(h.cfg, short_id)["status"] == "draft" and started == []
    assert server.request("/upload-short?name=a.mp4", b"abc")[0] == 403
    status, page = server.request("/shorts")
    assert status == 200 and b'value="publish"' not in page


def test_dashboard_review_and_publish(env, serve):
    h, _ = env
    short_id = add_finished(h.cfg)
    server, started = serve()
    status, page = server.request("/shorts")
    assert status == 200 and b'value="publish"' in page and b"/short-file?" in page
    assert server.request(f"/short-file?id={short_id}", headers={"Range": "bytes=0-7"}) == (206, b"finished")
    assert server.request("/short-file?id=../state")[0] == 404

    r = server.post("/short", id=short_id, do="publish", title="T", sha=get(h.cfg, short_id)["sha256"])
    assert r["ok"] and get(h.cfg, short_id)["status"] == "approved"
    assert started == ["service-upload-publish.service"]


def test_dashboard_refuses_cross_site_posts(env, serve):
    h, _ = env
    short_id = add_finished(h.cfg)
    server, _ = serve()
    status, _ = server.request("/short", b"do=delete&id=" + short_id.encode(), {"Sec-Fetch-Site": "cross-site"})
    assert status == 403 and short_id in st.load(h.cfg)["shorts"]


def test_make_shorts_button_on_previous_uploads(env, serve):
    h, _ = env
    upload_service(h)
    with_key(h.cfg)
    server, started = serve()
    assert b"Make shorts" in server.request("/recordings?show=done")[1]
    assert server.post("/make-shorts", name=SUNDAY)["ok"]
    assert started == ["service-upload-shorts.service"]
    assert st.load(h.cfg)["jobs"][SUNDAY]["status"] == "queued"


def test_overview_queue_lists_recordings_and_shorts_together(env, serve):
    h, _ = env
    upload_service(h)
    server, _ = serve()
    assert b"In the queue \xc2\xb7" not in server.request("/")[1]

    waiting = "2026-05-24 10-15-00.mp4"
    h.add(waiting)
    shorts.request(h.cfg, SUNDAY)
    draft = add_finished(h.cfg, b"one", "Still a draft.mp4")
    approved = add_finished(h.cfg, b"two", "Going <up>.mp4")
    with st.edit(h.cfg) as data:
        data["shorts"][approved].update(status="approved", title="Going <up>")
    page = server.request("/")[1].decode()
    queue = page.split("<h2 id=queue>")[1].split("</table>")[0]
    assert queue.startswith("In the queue · 3</h2>")
    # one table: recordings, then shorts being published, then shorts still to be made
    assert queue.index(waiting) < queue.index("Going &lt;up&gt;") < queue.index(f"Make shorts from {SUNDAY}")
    assert "Waiting for an Anthropic API key" in queue
    assert get(h.cfg, draft)["title"] not in queue
    assert "1 new · 2 shorts" in page

    # once a recording's clips are chosen, they stand in for its job
    with st.edit(h.cfg) as data:
        data["jobs"][SUNDAY]["status"] = "working"
        clip = {"source": "service", "recording": SUNDAY, "start": 100.0, "end": 129.8, "title": "Hope"}
        data["shorts"]["abc"] = {**clip, "status": "making", "created": 1.0}
    queue = server.request("/")[1].decode().split("<h2 id=queue>")[1].split("</table>")[0]
    assert "Hope" in queue and "1:40.0 to 2:09.8" in queue and "Make shorts from" not in queue


def test_settings_keep_the_key_and_never_show_it(env, serve):
    h, _ = env
    server, _ = serve()
    server.post("/shorts-settings", api_key="sk-secret", per_service="2", card_title="C")
    server.post("/shorts-settings", api_key="", per_service="4", card_title="C")
    assert st.load_settings(h.cfg).api_key == "sk-secret" and st.load_settings(h.cfg).per_service == 4
    assert b"sk-secret" not in server.request("/shorts")[1]
    assert server.request("/media")[0] == 200
