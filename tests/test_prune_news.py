"""Selection logic for automatic News-folder pruning (unstarred, older than N days)."""
from datetime import datetime, timezone

from prune_news import select_prunable

NOW = datetime(2026, 7, 29, 12, 0, 0, tzinfo=timezone.utc)


def doc(name, modified, starred=False):
    return {"type": "DocumentType", "name": name,
            "modifiedClient": modified, "starred": starred}


def test_old_unstarred_is_pruned():
    docs = [doc("old-news", "2026-07-01T08:00:00Z")]
    starred, kept_recent, prunable = select_prunable(docs, days=10, now=NOW)
    assert [e["name"] for e in prunable] == ["old-news"]
    assert kept_recent == 0 and starred == []


def test_recent_unstarred_is_kept():
    docs = [doc("fresh-news", "2026-07-25T08:00:00Z")]
    starred, kept_recent, prunable = select_prunable(docs, days=10, now=NOW)
    assert prunable == [] and kept_recent == 1


def test_starred_is_kept_regardless_of_age():
    docs = [doc("keeper", "2025-01-01T08:00:00Z", starred=True)]
    starred, kept_recent, prunable = select_prunable(docs, days=10, now=NOW)
    assert prunable == [] and [e["name"] for e in starred] == ["keeper"]


def test_unparseable_timestamp_is_pruned():
    """Docs with missing/garbled modifiedClient can't be proven recent — prune."""
    docs = [doc("mystery", "not-a-date")]
    _, _, prunable = select_prunable(docs, days=10, now=NOW)
    assert [e["name"] for e in prunable] == ["mystery"]


def test_exact_boundary_is_pruned():
    """A doc modified exactly `days` ago is not newer than the cutoff — prune."""
    docs = [doc("boundary", "2026-07-19T12:00:00Z")]
    _, _, prunable = select_prunable(docs, days=10, now=NOW)
    assert [e["name"] for e in prunable] == ["boundary"]


def test_auto_prune_scope_is_pipeline_docs_only():
    """Automatic pruning must not touch manually-added files (WSJ papers,
    Atlantic articles) — only pipeline-generated dispatch_* docs qualify."""
    from prune_news import is_pipeline_doc
    assert is_pipeline_doc({"name": "dispatch_001_The-Worst-Lady"})
    assert is_pipeline_doc({"name": "dispatch_website_015_Some-Article"})
    assert not is_pipeline_doc({"name": "tB7eMT-WSJNewsPaper-4-1-2026.pdf"})
    assert not is_pipeline_doc({"name": "I Found It - The Atlantic.pdf"})
    assert not is_pipeline_doc({"name": ""})


def _tracker_with(tmp_path, entry):
    """TrackingManager backed by a temp file holding one entry."""
    import json
    from modules.tracking import TrackingManager
    f = tmp_path / "tracking.json"
    f.write_text(json.dumps({"fp1": entry}))
    return TrackingManager(tracking_file=str(f))


def test_expired_url_is_never_regathered(tmp_path):
    """A pruned (remarkable_expired) article must count as processed even
    though its device copy is gone and its local PDF may be missing."""
    tm = _tracker_with(tmp_path, {
        "read_online_url": "https://thedispatch.com/article/pruned-piece/",
        "remarkable_expired": True,
        "remarkable_uploaded": False,
        "success": False,
        "pdf_path": "/nonexistent/pruned.pdf",
    })
    assert tm.is_url_processed("https://thedispatch.com/article/pruned-piece/")
    from modules.tracking import normalize_article_url
    assert normalize_article_url("https://thedispatch.com/article/pruned-piece/") in tm.get_processed_urls()


def test_cleanup_keeps_expired_entries(tmp_path):
    """cleanup_tracking_data must not drop expired entries (dropping one
    would make the article look new and get re-downloaded)."""
    tm = _tracker_with(tmp_path, {
        "read_online_url": "https://thedispatch.com/article/pruned-piece/",
        "remarkable_expired": True,
        "success": False,
        "pdf_path": "/nonexistent/pruned.pdf",
    })
    tm.cleanup_tracking_data()
    assert "fp1" in tm.processed_emails


# ---- local PDF cleanup ----

def test_local_prune_deletes_old_uploaded_pdfs(tmp_path):
    import os, time
    from prune_news import select_local_prunable
    old = tmp_path / "dispatch_001_Old.pdf"
    old.write_bytes(b"x")
    eleven_days = 11 * 86400
    os.utime(old, (time.time() - eleven_days, time.time() - eleven_days))
    tracking = {str(old): {"remarkable_uploaded": True}}
    assert select_local_prunable([old], tracking, days=10) == [old]


def test_local_prune_keeps_recent_and_pending(tmp_path):
    import os, time
    from prune_news import select_local_prunable
    recent = tmp_path / "dispatch_002_Recent.pdf"     # uploaded but young
    recent.write_bytes(b"x")
    pending = tmp_path / "dispatch_003_Pending.pdf"   # old but NOT uploaded
    pending.write_bytes(b"x")
    old = time.time() - 11 * 86400
    os.utime(pending, (old, old))
    tracking = {str(recent): {"remarkable_uploaded": True},
                str(pending): {"remarkable_uploaded": False}}
    assert select_local_prunable([recent, pending], tracking, days=10) == []


def test_local_prune_expired_and_orphans_go(tmp_path):
    import os, time
    from prune_news import select_local_prunable
    expired = tmp_path / "dispatch_004_Expired.pdf"   # pruned from device
    expired.write_bytes(b"x")
    orphan = tmp_path / "dispatch_005_Orphan.pdf"     # no tracking entry
    orphan.write_bytes(b"x")
    old = time.time() - 11 * 86400
    for f in (expired, orphan):
        os.utime(f, (old, old))
    tracking = {str(expired): {"remarkable_uploaded": False,
                               "remarkable_expired": True}}
    got = select_local_prunable([expired, orphan], tracking, days=10)
    assert sorted(p.name for p in got) == ["dispatch_004_Expired.pdf",
                                           "dispatch_005_Orphan.pdf"]


# ---------------------------------------------------------------------------
# Debug artefact hygiene: debug_html/ snapshots and temp_pdfs/ leftovers
# ---------------------------------------------------------------------------

def _age(path, days):
    import os, time
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def test_debug_prune_removes_old_snapshots_and_temp_dirs_only(tmp_path):
    from prune_news import run_debug_prune
    old_html = tmp_path / "page_20260401_000000_before_cleanup.html"; old_html.write_text("x"); _age(old_html, 30)
    new_html = tmp_path / "page_20260916_000000_before_cleanup.html"; new_html.write_text("x")
    tmp = tmp_path / "temp_pdfs"
    old_dir = tmp / "old_article"; old_dir.mkdir(parents=True); (old_dir / "page_1_main.pdf").write_bytes(b"x"); _age(old_dir, 30)
    new_dir = tmp / "new_article"; new_dir.mkdir(); (new_dir / "page_1_main.pdf").write_bytes(b"x")

    removed = run_debug_prune(days=10, debug_dir=tmp_path)

    assert removed == 2
    assert not old_html.exists() and new_html.exists()
    assert not old_dir.exists() and new_dir.exists()


def test_debug_prune_missing_dir_is_noop(tmp_path):
    from prune_news import run_debug_prune
    assert run_debug_prune(days=10, debug_dir=tmp_path / "nope") == 0


# ---------------------------------------------------------------------------
# Disk hygiene: pending uploads must not pile up forever, and "done" must not
# depend on a local file for anything older than the prune window.
# ---------------------------------------------------------------------------
import json
from datetime import timedelta


def _tracking(tmp_path, entries):
    tf = tmp_path / "dispatch_tracking.json"
    data = {}
    for i, (name, days_old, status) in enumerate(entries):
        pdf = tmp_path / f"{name}.pdf"; pdf.write_bytes(b"x" * 10)
        data[f"fp{i}"] = {"subject": name, "pdf_path": str(pdf), "success": True,
                          "processed_date": (NOW - timedelta(days=days_old)).isoformat(),
                          "remarkable_uploaded": status == "uploaded",
                          **({"remarkable_expired": True} if status == "expired" else {})}
    tf.write_text(json.dumps(data))
    return tf


def test_abandon_stale_pending_marks_expired_and_deletes_pdf(tmp_path):
    from prune_news import abandon_stale_pending
    tf = _tracking(tmp_path, [("stale-pending", 20, "pending"), ("fresh-pending", 3, "pending"),
                              ("old-uploaded", 20, "uploaded")])

    n = abandon_stale_pending(days=10, tracking_files=[tf], now=NOW)

    data = json.loads(tf.read_text())
    by = {e["subject"]: e for e in data.values()}
    assert n == 1
    assert by["stale-pending"]["remarkable_expired"] is True
    assert not (tmp_path / "stale-pending.pdf").exists()
    assert "remarkable_expired" not in by["fresh-pending"] and (tmp_path / "fresh-pending.pdf").exists()
    assert "remarkable_expired" not in by["old-uploaded"] and (tmp_path / "old-uploaded.pdf").exists()


def test_abandon_stale_pending_without_date_uses_pdf_mtime(tmp_path):
    from prune_news import abandon_stale_pending
    tf = _tracking(tmp_path, [("undated", 0, "pending")])
    data = json.loads(tf.read_text()); next(iter(data.values())).pop("processed_date"); tf.write_text(json.dumps(data))
    _age(tmp_path / "undated.pdf", 30)
    assert abandon_stale_pending(days=10, tracking_files=[tf]) == 1


def test_check_disk_free_reports_gb(tmp_path):
    from unittest.mock import patch
    from collections import namedtuple
    from prune_news import check_disk_free
    usage = namedtuple("usage", "total used free")
    with patch("shutil.disk_usage", return_value=usage(100e9, 98.5e9, 1.5e9)):
        assert round(check_disk_free(tmp_path), 1) == 1.5


# ---------------------------------------------------------------------------
# Playwright browser-cache prune: drop builds the installed Playwright no
# longer references (left behind by upgrades), keep everything it does.
# ---------------------------------------------------------------------------

def _fake_playwright_cache(tmp_path):
    cache = tmp_path / "ms-playwright"
    for d in ("chromium-1234", "chromium_headless_shell-1234", "ffmpeg-1011",
              "chromium-1200", "chromium_headless_shell-1200", "ffmpeg-1009",
              ".links"):
        (cache / d).mkdir(parents=True)
        if d != ".links":
            (cache / d / "payload").write_bytes(b"x" * 10)
    manifest = tmp_path / "browsers.json"
    manifest.write_text(json.dumps({"browsers": [
        {"name": "chromium", "revision": "1234", "installByDefault": True},
        {"name": "chromium-headless-shell", "revision": "1234", "installByDefault": True},
        {"name": "firefox", "revision": "1538", "installByDefault": True},
        {"name": "ffmpeg", "revision": "1011", "installByDefault": True},
    ]}))
    return cache, manifest


def test_playwright_prune_removes_only_unreferenced_builds(tmp_path):
    from prune_news import run_playwright_prune
    cache, manifest = _fake_playwright_cache(tmp_path)

    removed = run_playwright_prune(cache_dir=cache, browsers_json=manifest)

    assert sorted(removed) == ["chromium-1200", "chromium_headless_shell-1200", "ffmpeg-1009"]
    assert sorted(p.name for p in cache.iterdir()) == [
        ".links", "chromium-1234", "chromium_headless_shell-1234", "ffmpeg-1011"]


def test_playwright_prune_keeps_everything_when_manifest_unreadable(tmp_path):
    """A missing/garbled manifest must never turn into 'delete the browser'."""
    from prune_news import run_playwright_prune
    cache, _ = _fake_playwright_cache(tmp_path)
    before = sorted(p.name for p in cache.iterdir())

    removed = run_playwright_prune(cache_dir=cache, browsers_json=tmp_path / "nope.json")

    assert removed == []
    assert sorted(p.name for p in cache.iterdir()) == before


def test_playwright_prune_ignores_foreign_dirs(tmp_path):
    """Only Playwright-shaped names (<browser>-<revision>) are candidates."""
    from prune_news import run_playwright_prune
    cache, manifest = _fake_playwright_cache(tmp_path)
    (cache / "my-notes").mkdir()
    (cache / "README").write_text("keep")

    removed = run_playwright_prune(cache_dir=cache, browsers_json=manifest)

    assert "my-notes" not in removed
    assert (cache / "my-notes").is_dir() and (cache / "README").exists()


def test_playwright_prune_respects_other_users_of_cache_and_overrides(tmp_path):
    from prune_news import run_playwright_prune
    cache, manifest = _fake_playwright_cache(tmp_path)
    (cache / "reports-2026").mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (cache / ".links" / "second-package").write_text(str(other))
    (other / "browsers.json").write_text(json.dumps({"browsers": [
        {"name": "chromium", "revision": "1200"},
        {"name": "ffmpeg", "revision": "1011", "revisionOverrides": {"mac12": "1009"}},
    ]}))
    assert run_playwright_prune(cache, manifest) == ["chromium_headless_shell-1200"]
    assert (cache / "reports-2026").is_dir()


def test_playwright_prune_fails_closed_on_broken_registration(tmp_path):
    from prune_news import run_playwright_prune
    cache, manifest = _fake_playwright_cache(tmp_path)
    (cache / ".links" / "second-package").write_text(str(tmp_path))
    manifest2 = tmp_path / "second.json"
    manifest.rename(manifest2)
    assert run_playwright_prune(cache, manifest2) == []


def test_playwright_package_local_mode_skips_shared_cache(tmp_path, monkeypatch):
    from prune_news import run_playwright_prune
    cache, manifest = _fake_playwright_cache(tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "0")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert run_playwright_prune(browsers_json=manifest) == []
