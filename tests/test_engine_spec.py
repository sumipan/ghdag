import pytest
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.llm.engines import EngineModelError, validate_engine_model
@pytest.mark.parametrize(("model", "ok"), [("composer-2.5", True), ("composer-9", False)])
def test_cursor_allowed_models(model: str, ok: bool) -> None:
    models = {"cursor": ENGINE_SPECS["cursor"].allowed_models}
    if ok:
        assert validate_engine_model("cursor", model, models=models) == model
    else:
        assert pytest.raises(EngineModelError, validate_engine_model, "cursor", model, models=models).value.code == "MODEL_NOT_ALLOWED"
