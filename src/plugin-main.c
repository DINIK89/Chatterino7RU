/*
Donation Tools Transitions
Переходы для OBS (между сценами и показ/скрытие источников) с теми же эффектами,
что в карточках программы Donation Tools.
*/

#include <obs-module.h>
#include <graphics/graphics.h>
#include <util/bmem.h>
#include <plugin-support.h>
#include <graphics/vec2.h>

OBS_DECLARE_MODULE()
OBS_MODULE_USE_DEFAULT_LOCALE(PLUGIN_NAME, "en-US")

#define S_EFFECT "effect"

static const char *effect_ids[] = {"slideleft", "slideright", "slideup", "slidedown", "fade", "zoom",
				   "cube",      "flip",       "flipx",   "blur",      "drop"};
#define EFFECT_COUNT (sizeof(effect_ids) / sizeof(effect_ids[0]))

struct dt_info {
	obs_source_t *source;
	gs_effect_t *effect;
	gs_eparam_t *a_param;
	gs_eparam_t *b_param;
	gs_eparam_t *prog_param;
	gs_eparam_t *mode_param;
	gs_eparam_t *size_param;
	int mode;
};

static const char *dt_get_name(void *unused)
{
	UNUSED_PARAMETER(unused);
	return obs_module_text("DT.Name");
}

static void dt_update(void *data, obs_data_t *settings)
{
	struct dt_info *s = data;
	int mode = (int)obs_data_get_int(settings, S_EFFECT);
	if (mode < 0 || mode >= (int)EFFECT_COUNT)
		mode = 0;
	s->mode = mode;
}

static void *dt_create(obs_data_t *settings, obs_source_t *source)
{
	struct dt_info *s = bzalloc(sizeof(*s));
	s->source = source;

	char *file = obs_module_file("dt_transition.effect");
	if (!file) {
		obs_log(LOG_ERROR, "dt_transition.effect not found");
		bfree(s);
		return NULL;
	}

	obs_enter_graphics();
	char *error = NULL;
	s->effect = gs_effect_create_from_file(file, &error);
	obs_leave_graphics();
	bfree(file);

	if (!s->effect) {
		obs_log(LOG_ERROR, "could not compile dt_transition.effect: %s", error ? error : "unknown error");
		bfree(error);
		bfree(s);
		return NULL;
	}
	bfree(error);

	s->a_param = gs_effect_get_param_by_name(s->effect, "tex_a");
	s->b_param = gs_effect_get_param_by_name(s->effect, "tex_b");
	s->prog_param = gs_effect_get_param_by_name(s->effect, "prog");
	s->mode_param = gs_effect_get_param_by_name(s->effect, "mode");
	s->size_param = gs_effect_get_param_by_name(s->effect, "size");

	dt_update(s, settings);
	return s;
}

static void dt_destroy(void *data)
{
	struct dt_info *s = data;
	if (s->effect) {
		obs_enter_graphics();
		gs_effect_destroy(s->effect);
		obs_leave_graphics();
	}
	bfree(s);
}

static void dt_callback(void *data, gs_texture_t *a, gs_texture_t *b, float t, uint32_t cx, uint32_t cy)
{
	struct dt_info *s = data;
	struct vec2 size;
	vec2_set(&size, (float)cx, (float)cy);

	const bool previous = gs_framebuffer_srgb_enabled();
	gs_enable_framebuffer_srgb(true);

	gs_effect_set_texture_srgb(s->a_param, a);
	gs_effect_set_texture_srgb(s->b_param, b);
	gs_effect_set_float(s->prog_param, t);
	gs_effect_set_float(s->mode_param, (float)s->mode);
	gs_effect_set_vec2(s->size_param, &size);

	while (gs_effect_loop(s->effect, "DT"))
		gs_draw_sprite(NULL, 0, cx, cy);

	gs_enable_framebuffer_srgb(previous);
}

static void dt_video_render(void *data, gs_effect_t *effect)
{
	struct dt_info *s = data;
	obs_transition_video_render(s->source, dt_callback);
	UNUSED_PARAMETER(effect);
}

static float mix_a(void *data, float t)
{
	UNUSED_PARAMETER(data);
	return 1.0f - t;
}

static float mix_b(void *data, float t)
{
	UNUSED_PARAMETER(data);
	return t;
}

static bool dt_audio_render(void *data, uint64_t *ts_out, struct obs_source_audio_mix *audio, uint32_t mixers,
			    size_t channels, size_t sample_rate)
{
	struct dt_info *s = data;
	return obs_transition_audio_render(s->source, ts_out, audio, mixers, channels, sample_rate, mix_a, mix_b);
}

static enum gs_color_space dt_get_color_space(void *data, size_t count, const enum gs_color_space *preferred_spaces)
{
	UNUSED_PARAMETER(count);
	UNUSED_PARAMETER(preferred_spaces);
	struct dt_info *s = data;
	return obs_transition_video_get_color_space(s->source);
}

static obs_properties_t *dt_properties(void *data)
{
	UNUSED_PARAMETER(data);
	obs_properties_t *props = obs_properties_create();
	obs_property_t *list = obs_properties_add_list(props, S_EFFECT, obs_module_text("DT.Effect"),
						       OBS_COMBO_TYPE_LIST, OBS_COMBO_FORMAT_INT);
	for (size_t i = 0; i < EFFECT_COUNT; i++) {
		char key[64];
		snprintf(key, sizeof(key), "DT.Effect.%s", effect_ids[i]);
		obs_property_list_add_int(list, obs_module_text(key), (long long)i);
	}
	return props;
}

static void dt_defaults(obs_data_t *settings)
{
	obs_data_set_default_int(settings, S_EFFECT, 0);
}

static struct obs_source_info dt_transition = {
	.id = "dt_transition",
	.type = OBS_SOURCE_TYPE_TRANSITION,
	.get_name = dt_get_name,
	.create = dt_create,
	.destroy = dt_destroy,
	.update = dt_update,
	.video_render = dt_video_render,
	.audio_render = dt_audio_render,
	.get_properties = dt_properties,
	.get_defaults = dt_defaults,
	.video_get_color_space = dt_get_color_space,
};

bool obs_module_load(void)
{
	obs_register_source(&dt_transition);
	obs_log(LOG_INFO, "loaded (version %s)", PLUGIN_VERSION);
	return true;
}

void obs_module_unload(void)
{
	obs_log(LOG_INFO, "unloaded");
}
