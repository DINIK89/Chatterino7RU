#pragma once

#ifdef __cplusplus
extern "C" {
#endif

/* Shows the window with animated previews of all effects (modal).
 * Returns the number of the chosen effect, or -1 if the window was closed without a choice. */
int dt_gallery_exec(int current);

#ifdef __cplusplus
}
#endif
