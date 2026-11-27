from dataclasses import dataclass
from itertools import count
from math import cos, exp, radians
from typing import TYPE_CHECKING, Any, ClassVar, cast

from mods_base import ENGINE, BoolOption, build_mod, get_pc, hook
from networking import add_network_functions
from networking.decorators import host, targeted
from unrealsdk import find_enum, find_object, unreal
from unrealsdk.unreal import WeakPointer

from tweens import Tween, circ_out, cubic_in_out, cubic_out, elastic_out, quad_out
from uemath import Vector, clamp

if TYPE_CHECKING:
    from common import Actor, AkEvent, WillowGameEngine, WillowPlayerController, WillowPlayerPawn, WorldInfo

try:
    from importlib.resources import as_file, files

    import blaudio

    HAS_BLAUDIO = True
    resource = files(__package__).joinpath("drag_dirt2.mp3")

    with as_file(resource) as asset_path:
        blaudio.add(
            {"slide": asset_path.absolute()},
            namespace="sliding",
            bank_name="sfx",
            positioning="perspective",
            looping=True,
            stop_events={"slide": "slide_stop"},
        )

    START_SLIDE = cast("AkEvent", find_object("AkEvent", "Transient.sliding.sfx.slide"))
    STOP_SLIDE = cast("AkEvent", find_object("AkEvent", "Transient.sliding.sfx.slide_stop"))
except ImportError:
    HAS_BLAUDIO = False

ENABLE_SLIDE_SOUND = BoolOption(
    "Slide SFX",
    True,
    true_text="Enabled",
    false_text="Disabled",
    description="Enable or disable the slide sound effect. (Only available if 'blaudio' is installed)",
)

SLIDE_SPEED_DEFAULT: float = 2.2
CROUCHED_PCT_DEFAULT: float = 0.5
GRACE_SLIDE_DEVIATION: float = cos(radians(75.0))  # cosine threshold against the smoothed heading
MAX_TURN_DRAG: float = 4.0  # per second at a full reversal
BASE_DRAG: float = 0.7  # CrouchedPct lost per second
DOWNHILL_GAIN: float = 0.0035  # per cm descended; 200 cm/s descent offsets base drag
UPHILL_DRAG: float = 0.004  # per cm climbed
MAX_SLIDE_SPEED: float = SLIDE_SPEED_DEFAULT * 1.5
MOVE_DIR_LERP_SPEED: float = 0.75  # 1.0 means we instantly change direction, 0.0 means we never change direction


@dataclass
class SlideJump:
    pawn: WeakPointer[WillowPlayerPawn]
    takeoff_velocity: Vector | None
    slide_on_landing: bool = False


@dataclass
class PlayerSlideState:
    slide_id: int
    pawn: WeakPointer[WillowPlayerPawn]
    old_z: float
    move_direction: Vector


class State:
    slide: ClassVar[PlayerSlideState | None] = None
    slide_jump: ClassVar[SlideJump | None] = None
    tweener: ClassVar[Tween] = Tween()


SLIDE_IDS = count(1)
# Only active remote slides
# keyed by PlayerReplicationInfo.PlayerID on the host.
CLIENTS_SLIDE_STATES: dict[int, PlayerSlideState] = {}

e_net_mode: WorldInfo.ENetMode = cast("WorldInfo.ENetMode", find_enum("ENetMode"))
e_physics: Actor.EPhysics = cast("Actor.EPhysics", find_enum("EPhysics"))


def is_client() -> bool:
    return cast("WillowGameEngine", ENGINE).GetCurrentWorldInfo().NetMode == e_net_mode.NM_Client


def tween_slide(pc: WillowPlayerController) -> None:
    if State.tweener.is_running():
        State.tweener.kill()
    arms = pc.Pawn.Arms
    if not arms.Attachments:
        return
    State.tweener = Tween()
    t = State.tweener
    t.tween_property(
        arms.SkeletalMesh.RotOrigin,
        "Pitch",
        final_value=500,
        duration=0.2,
    ).from_current().transition(cubic_in_out)
    t.tween_property(
        arms.SkeletalMesh.RotOrigin,
        "Yaw",
        final_value=-200,
        duration=0.4,
    ).from_current().transition(quad_out)
    t.tween_property(
        arms.SkeletalMesh.RotOrigin,
        "Roll",
        final_value=-6300,
        duration=0.5,
    ).from_current().transition(cubic_out)
    t.tween_property(
        arms.SkeletalMesh.Origin,
        "X",
        final_value=30,
        duration=1.2,
    ).from_current().transition(elastic_out)
    t.tween_property(
        arms.SkeletalMesh.Origin,
        "Y",
        final_value=-14.5,
        duration=0.5,
    ).from_current().transition(circ_out)
    t.tween_property(
        arms.SkeletalMesh.Origin,
        "Z",
        final_value=-175,
        duration=0.5,
    ).from_current().transition(circ_out)
    t.set_parallel(True)
    t.start()


def tween_reset(pc: WillowPlayerController) -> None:
    if State.tweener.is_running():
        State.tweener.kill()
    arms = pc.Pawn.Arms
    if not arms.Attachments:
        return
    State.tweener = Tween()
    t = State.tweener
    State.tweener = Tween()
    t = State.tweener
    t.tween_property(
        arms.SkeletalMesh.RotOrigin,
        "Pitch",
        final_value=0,
        duration=0.5,
    ).from_current().transition(cubic_in_out)
    t.tween_property(
        arms.SkeletalMesh.RotOrigin,
        "Yaw",
        final_value=0,
        duration=0.4,
    ).from_current().transition(quad_out)
    t.tween_property(
        arms.SkeletalMesh.RotOrigin,
        "Roll",
        final_value=0,
        duration=0.3,
    ).from_current().transition(cubic_in_out)
    t.tween_property(
        arms.SkeletalMesh.Origin,
        "X",
        final_value=40,
        duration=0.4,
    ).from_current().transition(circ_out)
    t.tween_property(
        arms.SkeletalMesh.Origin,
        "Y",
        final_value=0,
        duration=0.6,
    ).from_current().transition(circ_out)
    t.tween_property(
        arms.SkeletalMesh.Origin,
        "Z",
        final_value=-167,
        duration=0.5,
    ).from_current().transition(circ_out)
    t.set_parallel(True)
    t.start()


@host.json_message
def server_set_slide_jump_velocity(vel_x: float, vel_y: float) -> None:
    pc = cast("WillowPlayerController", server_set_slide_jump_velocity.sender.Owner)
    if pc.Pawn is None:
        return
    pc.Pawn.Velocity.X = vel_x
    pc.Pawn.Velocity.Y = vel_y


@host.json_message
def server_exit_slide(slide_id: int) -> None:
    player_id = server_exit_slide.sender.PlayerID
    data = CLIENTS_SLIDE_STATES.get(player_id)
    if data is not None and data.slide_id == slide_id:
        del CLIENTS_SLIDE_STATES[player_id]
        if (pawn := data.pawn()) is not None:
            pawn.CrouchedPct = CROUCHED_PCT_DEFAULT


def exit_slide(pc: WillowPlayerController) -> None:
    if (data := State.slide) is None:
        return
    State.slide = None
    if is_client():
        server_exit_slide(data.slide_id)
    if (pawn := data.pawn()) is not None:
        pawn.CrouchedPct = CROUCHED_PCT_DEFAULT
        if pc.Pawn == pawn:
            tween_reset(pc)
        if HAS_BLAUDIO and ENABLE_SLIDE_SOUND.value:
            pawn.PlayAkEvent(STOP_SLIDE)


@targeted.json_message
def client_exit_slide(slide_id: int) -> None:
    # A late stop from the host must not cancel a newer landing slide.
    if State.slide is not None and State.slide.slide_id == slide_id:
        exit_slide(cast("WillowPlayerController", get_pc()))


def start_slide(pawn: WillowPlayerPawn, slide_id: int) -> PlayerSlideState:
    direction = Vector(pawn.Velocity)
    direction.z = 0
    pawn.CrouchedPct = SLIDE_SPEED_DEFAULT
    return PlayerSlideState(slide_id, WeakPointer(pawn), pawn.Location.Z, direction.normalize())


@host.json_message
def server_enter_slide(slide_id: int) -> None:
    pri = server_enter_slide.sender
    pawn = cast("WillowPlayerController", pri.Owner).GetWillowPlayerPawn()
    for player_id, data in CLIENTS_SLIDE_STATES.copy().items():
        if data.pawn() is None:
            del CLIENTS_SLIDE_STATES[player_id]
    if pawn is not None:
        CLIENTS_SLIDE_STATES[pri.PlayerID] = start_slide(pawn, slide_id)


def enter_slide(pc: WillowPlayerController) -> None:
    """The client wants to slide, sends the request to the server but can already start the vfx"""
    if State.slide is not None:
        return
    State.slide = start_slide(pc.GetWillowPlayerPawn(), next(SLIDE_IDS))
    if is_client():
        server_enter_slide(State.slide.slide_id)
    tween_slide(pc)
    if HAS_BLAUDIO and ENABLE_SLIDE_SOUND.value:
        pc.Pawn.PlayAkEvent(START_SLIDE)


def slide(
    pawn: WillowPlayerPawn,
    slide_data: PlayerSlideState,
    delta_time: float,
) -> None:
    """Advance one player's slide on their local or authoritative movement step."""
    z_diff = pawn.Location.Z - slide_data.old_z
    slide_data.old_z = pawn.Location.Z
    speed = pawn.CrouchedPct - BASE_DRAG * delta_time
    speed -= z_diff * (DOWNHILL_GAIN if z_diff < 0 else UPHILL_DRAG)

    heading = Vector(pawn.Velocity)
    heading.z = 0
    # At a standstill there is no meaningful turn angle. Keep the last heading.
    if heading.magnitude_squared > 1e-6:
        heading.normalize()
        if slide_data.move_direction:
            dot = slide_data.move_direction.dot(heading)
            excess = clamp((GRACE_SLIDE_DEVIATION - dot) / (1 + GRACE_SLIDE_DEVIATION), 0.0, 1.0)
            speed *= exp(-MAX_TURN_DRAG * excess * delta_time)
            heading = slide_data.move_direction.lerp(heading, 1 - (1 - MOVE_DIR_LERP_SPEED) ** delta_time).normalize()
        slide_data.move_direction = heading

    pawn.CrouchedPct = clamp(speed, 0.0, MAX_SLIDE_SPEED)


def can_slide(pc: WillowPlayerController, pawn: WillowPlayerPawn) -> bool:
    accel = pawn.Acceleration
    return bool(pc.bDuck) and pawn.IsOnGroundOrShortFall() and not (accel.X == 0.0 and accel.Y == 0.0)


@hook("WillowGame.WillowPlayerInput:Jump")
def jump(
    obj: unreal.UObject,
    _args: unreal.WrappedStruct,
    _ret: Any,
    _func: unreal.BoundFunction,
) -> None:
    """If the client is sliding and wants to jump he stores his horizontal velocity and passes it later to the server"""
    pc = cast("WillowPlayerController", obj.Outer)
    pawn = pc.GetWillowPlayerPawn()
    if State.slide is not None and pawn is not None and State.slide.pawn() == pawn:
        vel: Vector = Vector(pawn.Velocity)
        vel.z = 0
        State.slide_jump = SlideJump(WeakPointer(pawn), vel)


def update_slide_jump(pc: WillowPlayerController, pawn: WillowPlayerPawn, slide_jump: SlideJump) -> None:
    if slide_jump.pawn() != pawn:
        State.slide_jump = None
        return

    if pawn.Physics == e_physics.PHYS_Falling:
        if (vel := slide_jump.takeoff_velocity) is not None:
            server_set_slide_jump_velocity(vel.x, vel.y)
            slide_jump.takeoff_velocity = None
            exit_slide(pc)
        return

    if pawn.Physics != e_physics.PHYS_Walking:
        State.slide_jump = None
        return

    if slide_jump.takeoff_velocity is not None:
        # Jump clears duck the pawn may need a movement tick to stand up.
        if not pawn.DoJump(True) and (pc.bDuck or not (pawn.bIsCrouched or pawn.bWantsToCrouch)):
            State.slide_jump = None
        return

    State.slide_jump = None
    if slide_jump.slide_on_landing and pc.bDuck:
        enter_slide(pc)


@hook("WillowGame.WillowPlayerController:PlayerWalking.PlayerMove")
def handle_move(
    obj: unreal.UObject,
    args: unreal.WrappedStruct,
    _ret: Any,
    _func: unreal.BoundFunction,
) -> None:
    pc = cast("WillowPlayerController", obj)
    if not pc.IsLocalPlayerController():
        return
    pawn = cast("WillowPlayerPawn", pc.Pawn)

    if pawn is None:
        State.slide_jump = None
        exit_slide(pc)
        return

    if (slide_jump := State.slide_jump) is not None:
        update_slide_jump(pc, pawn, slide_jump)

    if (data := State.slide) is None:
        return
    if data.pawn() != pawn or not can_slide(pc, pawn):
        exit_slide(pc)
        return
    slide(pawn, data, args.DeltaTime)
    if pawn.CrouchedPct <= CROUCHED_PCT_DEFAULT:
        exit_slide(pc)


@hook("WillowGame.WillowPlayerController:PlayerWalking.ProcessMove")
def handle_remote_move(
    obj: unreal.UObject,
    args: unreal.WrappedStruct,
    _ret: Any,
    _func: unreal.BoundFunction,
) -> None:
    # The host processes each remote player's moves even when the host isn't walking.
    pc = cast("WillowPlayerController", obj)
    if not CLIENTS_SLIDE_STATES or pc.IsLocalPlayerController():
        return
    pri = pc.PlayerReplicationInfo
    if pri is None or (data := CLIENTS_SLIDE_STATES.get(pri.PlayerID)) is None:
        return
    pawn = data.pawn()
    if pawn is None or pawn != pc.Pawn:
        del CLIENTS_SLIDE_STATES[pri.PlayerID]
        if pawn is not None:
            pawn.CrouchedPct = CROUCHED_PCT_DEFAULT
        return
    slide(pawn, data, args.DeltaTime)
    if pawn.CrouchedPct <= CROUCHED_PCT_DEFAULT:
        del CLIENTS_SLIDE_STATES[pri.PlayerID]
        pawn.CrouchedPct = CROUCHED_PCT_DEFAULT
        client_exit_slide(pri, data.slide_id)


@hook("WillowGame.WillowPlayerInput:DuckPressed")
def handle_duck(
    obj: unreal.UObject,
    _args: unreal.WrappedStruct,
    _ret: Any,
    _func: unreal.BoundFunction,
) -> None:
    """The Client should check itself if he wants to slide"""
    pc = cast("WillowPlayerController", obj.Outer)
    pawn = pc.Pawn
    if pawn is None:
        return
    if pawn.Physics == e_physics.PHYS_Falling:
        if (slide_jump := State.slide_jump) is not None and slide_jump.pawn() == pawn:
            slide_jump.slide_on_landing = True
    elif pc.bInSprintState:
        enter_slide(pc)


mod = build_mod(
    hooks=[
        handle_move,
        handle_remote_move,
        handle_duck,
        jump,
    ],
    options=[
        ENABLE_SLIDE_SOUND,
    ],
)

add_network_functions(mod)
