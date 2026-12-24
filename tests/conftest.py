import importlib.util
import os
import sys

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import logging as _logging
import types as _types
import unittest.mock as _mock

_fake_config = _types.ModuleType("config")
_fake_config.BOT_TOKEN = "test-token"
_fake_config.GEMINI_API_KEY = "test-gemini-key"
_fake_config.ADMIN_ID = 999
_fake_config.ADMIN_IDS = ()
_fake_config.GOOGLE_SHEET_ID = None
_fake_config.GOOGLE_SHEET_NAME = "Leads"
_fake_config.GEMINI_MODEL = "gemini-4-helium"
_fake_config.GEMINI_MODELS = ["gemini-4-helium", "gemini-3.5-flash-lite", "gemini-3.8-flash"]
_fake_config.GEMINI_TIMEOUT_SEC = 12.0
_fake_config.GEMINI_THINKING_LEVEL = "low"
_fake_config.GEMINI_THINKING_BUDGET = -1
_fake_config.EMBEDDING_MODEL = "gemini-embedding-001"
_fake_config.EMBEDDING_DIM = 3072
_fake_config.MAX_HISTORY_CHARS = 6000
_fake_config.MAX_OUTPUT_TOKENS = 2048
_fake_config.OUTBOX_RETRY_INTERVAL_SEC = 300
_fake_config.OUTBOX_MAX_ATTEMPTS = 5
_fake_config.DAILY_USER_MESSAGE_LIMIT = 30
_fake_config.logger = _logging.getLogger("config")
sys.modules["config"] = _fake_config

_dotenv = _types.ModuleType("dotenv")
_dotenv.load_dotenv = lambda *a, **kw: None  # type: ignore
sys.modules["dotenv"] = _dotenv

for _mod_name in (
    "google",
    "google.auth",
    "google.oauth2",
    "google.oauth2.service_account",
    "google.genai",
    "google.genai.types",
    "google.genai.errors",
    "gspread",
):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = _types.ModuleType(_mod_name)

_genai = sys.modules["google.genai"]
_genai.Client = _mock.MagicMock  # type: ignore
_genai_types = sys.modules["google.genai.types"]
_genai_types.GenerateContentConfig = _mock.MagicMock  # type: ignore
_genai_types.AutomaticFunctionCallingConfig = _mock.MagicMock  # type: ignore
_genai_types.ThinkingConfig = _mock.MagicMock  # type: ignore
_genai_types.Content = _mock.MagicMock  # type: ignore
_genai_types.Part = _mock.MagicMock  # type: ignore

_genai_errors = sys.modules["google.genai.errors"]
class _APIError(Exception):
    def __init__(self, message="API error", code=500):
        super().__init__(message)
        self.code = code
        self.message = message

_genai_errors.APIError = _APIError  # type: ignore
class _ClientError(Exception):
    pass
_genai_errors.ClientError = _ClientError  # type: ignore
_genai.errors = _genai_errors  # type: ignore

_gspread = sys.modules["gspread"]
_gspread.Client = _mock.MagicMock  # type: ignore
_gspread.Worksheet = _mock.MagicMock  # type: ignore
_gspread.service_account = _mock.MagicMock()  # type: ignore

class _PassthroughDecorator:
    def __call__(self, *args, **kwargs):
        import inspect
        if len(args) == 1 and inspect.iscoroutinefunction(args[0]) and not kwargs:
            return args[0]
        def _decorator(func):
            return func
        return _decorator

    def __getattr__(self, name):
        return _PassthroughDecorator()


class _Observer:
    def __init__(self):
        self.handlers = []
        self.filters = []
        self.middlewares = []

    def __call__(self, *args, **kwargs):
        import inspect
        if len(args) == 1 and inspect.iscoroutinefunction(args[0]) and not kwargs:
            self.handlers.append((args[0], (), {}))
            return args[0]
        def _decorator(func):
            self.handlers.append((func, args, kwargs))
            return func
        return _decorator

    def middleware(self, *args, **kwargs):
        self.middlewares.extend(args)

    def filter(self, *args, **kwargs):
        self.filters.extend(args)


class _FakeRouter:
    def __init__(self, *args, **kwargs):
        self.message = _Observer()
        self.callback_query = _Observer()
        self.errors = _Observer()
        self.sub_routers = []
        self.events_isolation = kwargs.get("events_isolation")
        self.storage = kwargs.get("storage")
        self.fsm = _types.SimpleNamespace(
            events_isolation=self.events_isolation,
            storage=self.storage,
        )
        self.start_polling = _mock.AsyncMock()

    def include_router(self, router, *a, **kw):
        self.sub_routers.append(router)

    def middleware(self, *a, **kw):
        pass


class _FakeF:
    def __init__(self, expr="F", evaluator=None):
        self.expr = expr
        self._evaluator = evaluator or (lambda obj: obj)

    def __repr__(self):
        return self.expr

    def resolve(self, obj):
        return self._evaluator(obj)

    def __getattr__(self, name):
        parent = self._evaluator
        return _FakeF(f"{self.expr}.{name}", lambda obj: getattr(parent(obj), name, None))

    def __call__(self, *a, **kw):
        args = ", ".join(repr(x) for x in a)
        return _FakeF(f"{self.expr}({args})")

    def __eq__(self, other):
        parent = self._evaluator
        return _FakeF(f"{self.expr} == {other!r}", lambda obj: parent(obj) == other)

    def __ne__(self, other):
        parent = self._evaluator
        return _FakeF(f"{self.expr} != {other!r}", lambda obj: parent(obj) != other)

    def in_(self, items):
        return _FakeF(f"{self.expr}.in_({items!r})")

    def startswith(self, prefix):
        return _FakeF(f"{self.expr}.startswith({prefix!r})")

    def __invert__(self):
        return _FakeF(f"~{self.expr}")


_aiogram = _types.ModuleType("aiogram")
_aiogram.Router = _FakeRouter  # type: ignore
_aiogram.Dispatcher = _FakeRouter  # type: ignore
_aiogram.Bot = _mock.MagicMock  # type: ignore
_aiogram.BaseMiddleware = object  # type: ignore
_aiogram.F = _FakeF()  # type: ignore
sys.modules["aiogram"] = _aiogram

class _StubMessage:
    pass

class _StubCallbackQuery:
    pass

class _StubErrorEvent:
    def __init__(self, update=None, exception=None):
        self.update = update
        self.exception = exception

_aiogram_types_mod = _types.ModuleType("aiogram.types")
_aiogram_types_mod.Message = _StubMessage  # type: ignore
_aiogram_types_mod.CallbackQuery = _StubCallbackQuery  # type: ignore
_aiogram_types_mod.ErrorEvent = _StubErrorEvent  # type: ignore
_aiogram_types_mod.ReplyKeyboardMarkup = _mock.MagicMock  # type: ignore
_aiogram_types_mod.ReplyKeyboardRemove = _mock.MagicMock  # type: ignore
_aiogram_types_mod.KeyboardButton = _mock.MagicMock  # type: ignore
_aiogram_types_mod.InlineKeyboardMarkup = _mock.MagicMock  # type: ignore
_aiogram_types_mod.InlineKeyboardButton = _mock.MagicMock  # type: ignore
_aiogram_types_mod.BotCommand = _mock.MagicMock  # type: ignore
sys.modules["aiogram.types"] = _aiogram_types_mod
_aiogram.types = _aiogram_types_mod  # type: ignore

_aiogram_exceptions = _types.ModuleType("aiogram.exceptions")
class _TelegramAPIError(Exception):
    pass
_aiogram_exceptions.TelegramAPIError = _TelegramAPIError
sys.modules["aiogram.exceptions"] = _aiogram_exceptions
_aiogram.exceptions = _aiogram_exceptions  # type: ignore

_aiogram_filters = _types.ModuleType("aiogram.filters")
_aiogram_filters.Command = _PassthroughDecorator()  # type: ignore
_aiogram_filters.CommandStart = _PassthroughDecorator()  # type: ignore
_aiogram_filters.StateFilter = _PassthroughDecorator()  # type: ignore
sys.modules["aiogram.filters"] = _aiogram_filters

_aiogram_fsm = _types.ModuleType("aiogram.fsm")
sys.modules["aiogram.fsm"] = _aiogram_fsm

_aiogram_fsm_ctx = _types.ModuleType("aiogram.fsm.context")
_aiogram_fsm_ctx.FSMContext = object  # type: ignore
sys.modules["aiogram.fsm.context"] = _aiogram_fsm_ctx

_aiogram_fsm_state = _types.ModuleType("aiogram.fsm.state")
_aiogram_fsm_state.StatesGroup = object  # type: ignore


class _State:
    def __init__(self, state: str | None = None):
        self.state = state


_aiogram_fsm_state.State = _State  # type: ignore
sys.modules["aiogram.fsm.state"] = _aiogram_fsm_state


class _SimpleEventIsolation:
    def __init__(self, *args, **kwargs):
        pass


class _StorageKey:
    def __init__(self, bot_id: int, chat_id: int, user_id: int, thread_id: int | None = None, destiny: str = "default"):
        self.bot_id = bot_id
        self.chat_id = chat_id
        self.user_id = user_id
        self.thread_id = thread_id
        self.destiny = destiny


class _BaseStorage:
    async def set_state(self, key, state=None):
        raise NotImplementedError

    async def get_state(self, key):
        raise NotImplementedError

    async def set_data(self, key, data):
        raise NotImplementedError

    async def get_data(self, key):
        raise NotImplementedError

    async def update_data(self, key, data):
        current_data = await self.get_data(key=key)
        current_data.update(data)
        await self.set_data(key=key, data=current_data)
        return current_data.copy()

    async def close(self):
        pass


_aiogram_fsm_storage = _types.ModuleType("aiogram.fsm.storage")
_aiogram_fsm_storage_memory = _types.ModuleType("aiogram.fsm.storage.memory")
_aiogram_fsm_storage_memory.SimpleEventIsolation = _SimpleEventIsolation  # type: ignore
_aiogram_fsm_storage.memory = _aiogram_fsm_storage_memory  # type: ignore

_aiogram_fsm_storage_base = _types.ModuleType("aiogram.fsm.storage.base")
_aiogram_fsm_storage_base.BaseStorage = _BaseStorage  # type: ignore
_aiogram_fsm_storage_base.StorageKey = _StorageKey  # type: ignore
_aiogram_fsm_storage_base.StateType = object  # type: ignore
_aiogram_fsm_storage_base.DEFAULT_DESTINY = "default"  # type: ignore
_aiogram_fsm_storage.base = _aiogram_fsm_storage_base  # type: ignore

_aiogram_fsm.storage = _aiogram_fsm_storage  # type: ignore
sys.modules["aiogram.fsm.storage"] = _aiogram_fsm_storage
sys.modules["aiogram.fsm.storage.memory"] = _aiogram_fsm_storage_memory
sys.modules["aiogram.fsm.storage.base"] = _aiogram_fsm_storage_base

_aiogram_enums = _types.ModuleType("aiogram.enums")
class _ParseMode:
    HTML = "HTML"
class _ChatType:
    PRIVATE = "private"
    GROUP = "group"
    SUPERGROUP = "supergroup"
    CHANNEL = "channel"
_aiogram_enums.ParseMode = _ParseMode  # type: ignore
_aiogram_enums.ChatType = _ChatType  # type: ignore
sys.modules["aiogram.enums"] = _aiogram_enums

_aiogram_client = _types.ModuleType("aiogram.client")
_aiogram_client_default = _types.ModuleType("aiogram.client.default")
_aiogram_client_default.DefaultBotProperties = _mock.MagicMock  # type: ignore
sys.modules["aiogram.client"] = _aiogram_client
sys.modules["aiogram.client.default"] = _aiogram_client_default

_services_pkg = _types.ModuleType("services")
_services_pkg.__path__ = [os.path.join(PROJECT_ROOT, "services")]
sys.modules["services"] = _services_pkg

_sheets_mod = _types.ModuleType("services.sheets")
_sheets_mod.add_lead_to_sheet = _mock.AsyncMock(return_value=True)  # type: ignore
sys.modules["services.sheets"] = _sheets_mod
_services_pkg.sheets = _sheets_mod  # type: ignore

_llm_mod = _types.ModuleType("services.llm")
_llm_mod.get_ai_answer = _mock.AsyncMock(return_value="Test response")  # type: ignore
_llm_mod.clear_history = _mock.MagicMock()  # type: ignore
_llm_mod.reset_model_cooldowns = _mock.MagicMock()  # type: ignore
_llm_mod.client = _mock.MagicMock()  # type: ignore
sys.modules["services.llm"] = _llm_mod
_services_pkg.llm = _llm_mod  # type: ignore

_db_mod_stub = _types.ModuleType("services.db")
_db_mod_stub.init_db = _mock.AsyncMock()  # type: ignore
_db_mod_stub.log_dialog = _mock.AsyncMock()  # type: ignore
_db_mod_stub.clear_user_history = _mock.AsyncMock(return_value=0)  # type: ignore
_db_mod_stub.get_dialog_stats = _mock.AsyncMock(return_value={"total": 0, "users": 0, "today": 0})  # type: ignore
_db_mod_stub.get_stats = _db_mod_stub.get_dialog_stats
_db_mod_stub.upsert_user = _mock.AsyncMock()  # type: ignore
_db_mod_stub.set_user_language = _mock.AsyncMock()  # type: ignore
_db_mod_stub.get_user_language = _mock.AsyncMock(return_value=None)  # type: ignore
_db_mod_stub.upsert_document = _mock.AsyncMock(return_value={"is_replaced": False, "chunk_count": 0})  # type: ignore
_db_mod_stub.delete_document_by_name = _mock.AsyncMock(return_value=True)  # type: ignore
_db_mod_stub.delete_document_by_id = _mock.AsyncMock(return_value=True)  # type: ignore
_db_mod_stub.clear_all_documents = _mock.AsyncMock(return_value=0)  # type: ignore
_db_mod_stub.list_documents = _mock.AsyncMock(return_value=[])  # type: ignore
_db_mod_stub.get_all_chunks_with_metadata = _mock.AsyncMock(return_value=[])  # type: ignore
_db_mod_stub.has_documents = _mock.AsyncMock(return_value=False)  # type: ignore
_db_mod_stub.invalidate_chunks_cache = _mock.MagicMock()  # type: ignore


def _make_test_lead(**values):
    from services.models import Lead

    return Lead(id=1, status="pending", attempts=0, **values)


_db_mod_stub.create_lead = _mock.AsyncMock(side_effect=_make_test_lead)  # type: ignore
_db_mod_stub.mark_lead_sent = _mock.AsyncMock()  # type: ignore
_db_mod_stub.mark_lead_failed = _mock.AsyncMock()  # type: ignore
_db_mod_stub.get_pending_leads = _mock.AsyncMock(return_value=[])  # type: ignore
_db_mod_stub.count_pending_leads = _mock.AsyncMock(return_value=0)  # type: ignore
_db_mod_stub.get_failed_leads = _mock.AsyncMock(return_value=[])  # type: ignore
_db_mod_stub.count_failed_leads = _mock.AsyncMock(return_value=0)  # type: ignore
_db_mod_stub.get_user_lead_rate_status = _mock.AsyncMock(return_value=(0, None))  # type: ignore
_db_mod_stub.count_user_messages_today = _mock.AsyncMock(return_value=0)  # type: ignore
_db_mod_stub.DATA_DIR = os.path.join(PROJECT_ROOT, "data")
_db_mod_stub.engine = _mock.MagicMock(dispose=_mock.AsyncMock())  # type: ignore
sys.modules["services.db"] = _db_mod_stub
_services_pkg.db = _db_mod_stub  # type: ignore

_rag_mod_stub = _types.ModuleType("services.rag")
_rag_mod_stub.index_document = _mock.AsyncMock(return_value={"is_replaced": False, "chunk_count": 1})  # type: ignore
_rag_mod_stub.search_knowledge_base = _mock.AsyncMock(return_value=[])  # type: ignore
_rag_mod_stub.clear_query_embedding_cache = _mock.MagicMock()  # type: ignore
sys.modules["services.rag"] = _rag_mod_stub
_services_pkg.rag = _rag_mod_stub  # type: ignore

@pytest.fixture
def tmp_db(tmp_path):
    return str(tmp_path / "test_chat_history.db")


@pytest.fixture
async def db_module(monkeypatch, tmp_db):
    path = os.path.join(PROJECT_ROOT, "services", "db.py")
    spec = importlib.util.spec_from_file_location("services.db.testing", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "DB_FILE", tmp_db)
    try:
        yield module
    finally:
        await module.engine.dispose()


@pytest.fixture
async def real_db(db_module):
    await db_module.init_db()
    return db_module
