# ADR 0087. Scoped Home Assistant lighting

- Status: Accepted for implementation
- Date: 2026-11-29

A Runtime owner can authorize a light and a specific operation once and use it
from a foreground conversation. The existing generic MCP connection requires
confirmation per invocation and can offer many more entities than the owner
intends to control. The house has HA switches representing VMs and other
infrastructure, so the model must never be able to nominate an arbitrary
service, domain, entity ID or area.

CW2 owns the catalog labels and per-action grants. The operator configures one
private HA origin and a fixed catalog. The settings API edits only grants for
that catalog and uses a revision check to avoid overwriting recent changes.
The builtin Skill uses the existing Runtime audit and execution boundary.
It checks the authenticated owner session, active committed user turn and
current grant immediately before dispatch. Only absolute light commands are
available. Group commands resolve to individual authorized lights.

The HA integration independently limits its control endpoint to configured
`light` entities still exposed to Assist. It allows only typed light actions
and checks HA state before and after writes. A network failure, missing state
or failed readback yields an explicit unconfirmed result. The integration
has a light-control credential instead of receiving Runtime administrator
credentials or granting CW2 an HA administration token.

Assist uses a separate credential accepted only on one Runtime conversation
endpoint, an HA owner binding and a separate conversation session. The
endpoint may run the light Skill through the normal turn pipeline. Cascade
and OpenAI Live use the same policy after voice is enabled and user input is
committed. The legacy cloud realtime read-only projection keeps its existing
eligibility rules.

See [installation and acceptance](../operations/home-assistant.md).

## Device discovery extension

The authenticated integration catalog exposes paginated registry metadata. The
Runtime combines that metadata with explicit adapter bindings and owner
preferences. Registry membership, exposure and display priority convey no
execution authority. Existing lighting and climate bindings still use their
dedicated endpoints. Typed selector and button operations use explicit bindings.
A monitoring binding can read a switch's reported state. It cannot send a
switch service call.

The current-turn handler resolves the committed owner utterance locally. Live
voice exposes one scoped home function and reads the same committed transcript.
HA MCP remains available through its independently confirmed connection. A
scheduled device command requires a separate authorization model.

Daily Web and desktop voice explicitly select the cascade. An explicitly
started continuous call may exercise the same operations through its scoped
Live projection. Clear commands return the adapter's receipt immediately.
Comfort statements can read a known room through the same grants and feed
bounded observations into the current Character Kernel reply with tools
disabled. Runtime supplies any actionable question and binds its choices to
the session, originating turn and a two-minute expiry. An adjacent affirmative
reply consumes one offered choice after the original question was presented.
For voice this requires acknowledged spoken text. The executor rechecks the
current catalog and authorization before dispatch.
