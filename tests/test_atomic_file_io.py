"""원자적 파일 쓰기 유틸 테스트."""
import json

from app.core.file_io import atomic_write_text


def test_atomic_write_text_overwrites_cleanly_without_leftover_tmp(tmp_path):
    target = tmp_path / "nested" / "routes.json"
    atomic_write_text(target, json.dumps([{"id": 1}]))
    atomic_write_text(target, json.dumps([{"id": 2}]))

    assert json.loads(target.read_text(encoding="utf-8")) == [{"id": 2}]
    leftovers = [p for p in target.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
