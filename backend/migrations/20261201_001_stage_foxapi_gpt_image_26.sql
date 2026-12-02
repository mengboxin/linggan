-- Stage the newly available FoxAPI image models (GPT Image 2.6) in the platform catalog.
--
-- Same convention as 20260913_001_stage_foxapi_gpt_image_25_and_astra.sql:
-- each row inherits the closest existing platform model's connection as an
-- *admin draft*, but remains disabled. An administrator must verify the price
-- and enable it in the model console before credit users can select it.
-- Prices mirror the 2.5 variants (flare 2 credits, sunburst 3 credits) because
-- upstream charges 2.6 at the same rates as 2.5.
--
-- Existing customer-supplied FoxAPI keys do not use these rows; their runtime
-- catalog is refreshed by the model catalog sync scheduler
-- (services/model_catalog_sync.py).

WITH image_source AS (
    SELECT *
    FROM ai_models
    WHERE category = 'generate'
      AND (
          id = 'gpt-image-2'
          OR meta ->> 'model_name' = 'gpt-image-2'
      )
    ORDER BY enabled DESC, updated_at DESC
    LIMIT 1
), image_variants AS (
    SELECT *
    FROM (VALUES
        (
            'gpt-image-2.6-flare',
            'GPT Image 2.6 Flare',
            'GPT Image 2.6 生图模型（Flare 变体）。请在启用前核对 FoxAPI 成本与平台积分价格。',
            ARRAY['OpenAI', 'GPT Image 2.6', 'Flare', '生图']::TEXT[],
            2::NUMERIC,
            3
        ),
        (
            'gpt-image-2.6-sunburst',
            'GPT Image 2.6 Sunburst',
            'GPT Image 2.6 生图模型（Sunburst 变体）。请在启用前核对 FoxAPI 成本与平台积分价格。',
            ARRAY['OpenAI', 'GPT Image 2.6', 'Sunburst', '生图']::TEXT[],
            3::NUMERIC,
            4
        )
    ) AS variants(id, name, description, tags, price_credits, sort_order)
)
INSERT INTO ai_models (
    id, name, category, tags, description, cover_url, endpoint, api_key,
    provider, provider_logo, price_type, price_credits, enabled, is_featured,
    sort_order, meta
)
SELECT
    variants.id,
    variants.name,
    'generate',
    variants.tags,
    variants.description,
    source.cover_url,
    source.endpoint,
    source.api_key,
    source.provider,
    source.provider_logo,
    source.price_type,
    variants.price_credits,
    FALSE,
    TRUE,
    variants.sort_order,
    source.meta || jsonb_build_object(
        'model_name', variants.id,
        'responses_model', variants.id,
        'api_mode', 'responses',
        'use_openai_responses_image_generation', TRUE
    )
FROM image_source AS source
CROSS JOIN image_variants AS variants
ON CONFLICT (id) DO NOTHING;
