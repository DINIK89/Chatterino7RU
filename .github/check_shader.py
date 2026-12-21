# Convert the OBS effect to plain HLSL (the way libobs-d3d11 sees it) for an fxc compile check.
import re
s = open("data/dt_transition.effect", encoding="utf-8").read()
s = re.sub(r"sampler_state\s+texSampler\s*\{.*?\};", "SamplerState texSampler;", s, flags=re.S)
s = s.replace(": TARGET", ": SV_Target").replace("float4 pos : POSITION;", "float4 pos : SV_Position;")
s = s[: s.index("technique DT")]
open("dt_check.hlsl", "w", encoding="ascii").write(s)
