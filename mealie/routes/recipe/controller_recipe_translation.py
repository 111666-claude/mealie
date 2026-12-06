from fastapi import HTTPException, status

from mealie.routes._base.base_controllers import BaseUserController
from mealie.routes._base.controller import controller
from mealie.routes._base.routers import UserAPIRouter
from mealie.schema.recipe.recipe_translation import RecipeTranslateRequest, RecipeTranslationResult
from mealie.schema.response import ErrorResponse
from mealie.services.openai import OpenAINotEnabledException
from mealie.services.recipe.recipe_translation_service import RecipeTranslationService

router = UserAPIRouter(tags=["Recipe: Translation"])


@controller(router)
class RecipeTranslationController(BaseUserController):
    @router.post("/translate", response_model=RecipeTranslationResult)
    async def translate_recipe(self, payload: RecipeTranslateRequest) -> RecipeTranslationResult:
        """
        Translates the supplied recipe draft through the household glossary-aware AI flow.

        The response always carries a recoverable result: a translated draft with the
        original ids, quantities, units and step references preserved, or a
        ``validation_error`` envelope containing the untouched original draft and the
        list of glossary/structure problems. The request recipe is never persisted or
        overwritten by this endpoint.
        """

        service = RecipeTranslationService(self.repos, self.user, self.household, translator=self.translator)
        try:
            return await service.translate_draft(payload.recipe, payload.target_language)
        except OpenAINotEnabledException as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorResponse.respond(message=self.t("recipe.import-errors.ai-not-enabled")),
            ) from e
        except Exception as e:
            self.logger.exception("Recipe translation failed")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=ErrorResponse.respond(message=self.t("recipe.import-errors.ai-request-failed")),
            ) from e
