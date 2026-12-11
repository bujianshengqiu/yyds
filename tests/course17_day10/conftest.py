"""复用既有ASGI与专用测试库准备方式，避免第十天另造一套基础设施。"""

from tests.course17_day09.test_diagnosis_routes import route_app  # noqa: F401
from tests.course17_day09.test_session_store import diagnosis_store  # noqa: F401
