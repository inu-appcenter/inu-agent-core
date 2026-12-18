import pytest

from app.agent import route_memory as route_memory_module
from app.agent.episodes import episode_store
from app.agent.playbook import playbook_store
from app.agent.route_memory import route_memory
from app.core.config import settings


@pytest.fixture(autouse=True)
def isolated_memory(tmp_path, monkeypatch):
    """테스트가 실제 data/ 폴더·Redis의 에피소드·경로 기억·플레이북을 건드리지 않게 한다."""
    async def mock_embeddings(texts, backend=None):
        from app.llm.embeddings import MockEmbeddingBackend
        return MockEmbeddingBackend().embed(texts)

    # 로컬 .env의 운영 설정·시크릿이 기존 단위 테스트에 유입되지 않도록 격리한다(보안 테스트는 개별적으로 설정)
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "AGENT_ADMIN_API_KEY", "")
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "")

    # 경로 기억만 오프라인 임베딩을 쓴다(다른 테스트의 임베딩 설정은 건드리지 않는다)
    monkeypatch.setattr(route_memory_module, "get_embeddings", mock_embeddings)
    for store in (episode_store, route_memory, playbook_store):
        monkeypatch.setattr(store, "_redis_unavailable", True)
        monkeypatch.setattr(store, "_redis", None)
    monkeypatch.setattr(episode_store, "_dir", tmp_path)
    monkeypatch.setattr(episode_store, "_episode_index", {})
    monkeypatch.setattr(route_memory, "_file_path", tmp_path / "routes.json")
    monkeypatch.setattr(route_memory, "_cache", None)
    monkeypatch.setattr(playbook_store, "_file_path", tmp_path / "playbooks.json")
    monkeypatch.setattr(playbook_store, "_cache", None)
    yield
