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
#include <graphics/vec4.h>

OBS_DECLARE_MODULE()
OBS_MODULE_USE_DEFAULT_LOCALE(PLUGIN_NAME, "en-US")

#define S_EFFECT "effect"
#define PROBE 128         /* size of the grid used to find the visible content */
#define PROBE_FRAMES 3    /* the box is measured on the first frames, then kept */

/* The index is the number saved in the settings and used by the shader: never reorder, only append. */
static const char *effect_ids[] = {"slideleft", "slideright", "slideup", "slidedown", "fade",     "zoom",
				   "cube",      "flip",       "flipx",   "blur",      "drop",     "flipleft",
				   "flipdown",  "cuberight",  "cubeup",  "cubedown"};
#define EFFECT_COUNT (sizeof(effect_ids) / sizeof(effect_ids[0]))

/* Order in the drop-down list. */
static const int list_order[] = {0, 1, 2, 3, 6, 13, 14, 15, 11, 7, 8, 12, 4, 5, 9, 10};

struct dt_info {
	obs_source_t *source;
	gs_effect_t *effect;
	gs_eparam_t *a_param;
	gs_eparam_t *b_param;
	gs_eparam_t *prog_param;
	gs_eparam_t *mode_param;
	gs_eparam_t *size_param;
	gs_eparam_t *box_param;
	gs_texrender_t *probe;
	gs_stagesurf_t *stage;
	int frames;               /* non-empty frames measured */
	int min_x, min_y, max_x, max_y;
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
	s->box_param = gs_effect_get_param_by_name(s->effect, "box");

	dt_update(s, settings);
	return s;
}

static void dt_destroy(void *data)
{
	struct dt_info *s = data;
	obs_enter_graphics();
	gs_texrender_destroy(s->probe);
	gs_stagesurface_destroy(s->stage);
	gs_effect_destroy(s->effect);
	obs_leave_graphics();
	bfree(s);
}

static void dt_transition_start(void *data)
{
	struct dt_info *s = data;
	s->frames = 0;
}

/* Find the rectangle that holds all non-transparent pixels of both pictures. A source is often
 * much larger than what it shows (a full-screen browser source with a chat in one corner), and
 * the 3D effects must turn around the chat, not around the middle of the screen. */
static void dt_measure(struct dt_info *s, gs_texture_t *a, gs_texture_t *b)
{
	if (s->frames >= PROBE_FRAMES)
		return;
	if (!s->probe)
		s->probe = gs_texrender_create(GS_RGBA, GS_ZS_NONE);
	if (!s->stage)
		s->stage = gs_stagesurface_create(PROBE, PROBE, GS_RGBA);

	const bool previous = gs_framebuffer_srgb_enabled();
	bool drawn = false;

	gs_blend_state_push();
	gs_enable_blending(false);
	gs_enable_framebuffer_srgb(false);
	gs_texrender_reset(s->probe);
	if (gs_texrender_begin(s->probe, PROBE, PROBE)) {
		gs_ortho(0.0f, (float)PROBE, 0.0f, (float)PROBE, -100.0f, 100.0f);
		gs_matrix_push();
		gs_matrix_identity();
		gs_effect_set_texture(s->a_param, a);
		gs_effect_set_texture(s->b_param, b);
		while (gs_effect_loop(s->effect, "AlphaBox"))
			gs_draw_sprite(NULL, 0, PROBE, PROBE);
		gs_matrix_pop();
		gs_texrender_end(s->probe);
		drawn = true;
	}
	gs_enable_framebuffer_srgb(previous);
	gs_blend_state_pop();
	if (!drawn)
		return;

	gs_stage_texture(s->stage, gs_texrender_get_texture(s->probe));
	uint8_t *pixels;
	uint32_t linesize;
	if (!gs_stagesurface_map(s->stage, &pixels, &linesize))
		return;

	int min_x = PROBE, min_y = PROBE, max_x = -1, max_y = -1;
	for (int y = 0; y < PROBE; y++) {
		for (int x = 0; x < PROBE; x++) {
			if (pixels[y * linesize + x * 4] <= 5) /* practically transparent */
				continue;
			if (x < min_x)
				min_x = x;
			if (x > max_x)
				max_x = x;
			if (y < min_y)
				min_y = y;
			if (y > max_y)
				max_y = y;
		}
	}
	gs_stagesurface_unmap(s->stage);

	if (max_x < 0)
		return; /* nothing visible yet, try again on the next frame */
	if (!s->frames || min_x < s->min_x)
		s->min_x = min_x;
	if (!s->frames || min_y < s->min_y)
		s->min_y = min_y;
	if (!s->frames || max_x > s->max_x)
		s->max_x = max_x;
	if (!s->frames || max_y > s->max_y)
		s->max_y = max_y;
	s->frames++;
}

static void dt_callback(void *data, gs_texture_t *a, gs_texture_t *b, float t, uint32_t cx, uint32_t cy)
{
	struct dt_info *s = data;
	struct vec2 size;
	vec2_set(&size, (float)cx, (float)cy);

	dt_measure(s, a, b);
	struct vec4 box;
	if (s->frames)
		vec4_set(&box, (float)s->min_x / PROBE, (float)s->min_y / PROBE,
			 (float)(s->max_x + 1 - s->min_x) / PROBE, (float)(s->max_y + 1 - s->min_y) / PROBE);
	else
		vec4_set(&box, 0.0f, 0.0f, 1.0f, 1.0f);

	const bool previous = gs_framebuffer_srgb_enabled();
	gs_enable_framebuffer_srgb(true);

	gs_effect_set_texture_srgb(s->a_param, a);
	gs_effect_set_texture_srgb(s->b_param, b);
	gs_effect_set_float(s->prog_param, t);
	gs_effect_set_float(s->mode_param, (float)s->mode);
	gs_effect_set_vec2(s->size_param, &size);
	gs_effect_set_vec4(s->box_param, &box);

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
	for (size_t n = 0; n < EFFECT_COUNT; n++) {
		const int i = list_order[n];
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
	.transition_start = dt_transition_start,
	.video_render = dt_video_render,
	.audio_render = dt_audio_render,
	.get_properties = dt_properties,
	.get_defaults = dt_defaults,
	.video_get_color_space = dt_get_color_space,
};

MODULE_EXPORT const char *obs_module_name(void)
{
	return "DINIK Transitions";
}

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
