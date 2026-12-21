# Same token replacements as libobs-d3d11 (ShaderProcessor::BuildString), for an fxc compile check.
import re
s = open("data/dt_transition.effect", encoding="utf-8").read()
for word, new in (("POSITION", "SV_Position"), ("TARGET", "SV_Target"),
                  ("texture2d", "Texture2D"), ("sampler_state", "SamplerState")):
    s = re.sub(r"\b%s\b" % word, new, s)
s = re.sub(r"technique\s+\w+\s*\{\s*pass\s*\{[^}]*\}\s*\}", "", s)
open("dt_check.hlsl", "w", encoding="ascii").write("static const bool obs_glsl_compile = false;\n" + s)
