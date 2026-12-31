---
title: Aim and shells
nav_order: 13.5
---

# Aim and shells

For each main-gun shot of a tank (`gun_shot`), the converter writes a `salvo` row: where the gun pointed, the
enemy it was fired at, how far off the shell passed it, and how likely a hit was with that aim. A second row,
`impact`, marks where the shell ended. The 3DHeat viewer's **Aim & shells** window reads both
([Aim and shells](https://holdi601.github.io/3DHeat/aim-and-shells.html)).

## What the replay holds

- Every single shot of a tank gun (`gun_shot`), with no direction.
- Every projectile that hit a unit (`shot`), with the hit point. Shells that missed are not sent.
- Each tank's hull attitude, turret yaw and gun pitch (server replays: every player's view too).

So a shot's line comes from the turret at the moment of the shot: the hull's heading, pitch and roll, turned by
the turret's yaw and the gun's pitch. The shell flies that line with the drag and drop of its own shell type
(muzzle speed, mass, calibre and drag from your install).

## The target

The unit the shell hit, when a main-calibre hit of the shooter comes within 5 s and 2° of the line. Otherwise
the enemy ground unit the line passed nearest (within 3° and 4 km). A second enemy almost as near is named in
`alsoNear` (`targetHow` `nearest+ambiguous`).

## The columns

| Column | Meaning |
|---|---|
| `aimSide`, `aimUp` | where the shell passed the target, metres right of and over its middle (the middle is 1.2 m over the ground) |
| `aimDistance` | the target's range, m |
| `leadSide`, `leadUp` | the same against where the target's course and speed at the shot would have taken it |
| `turnSide`, `targetTurned`, `turnDegrees`, `speedChange` | the target's own move against that course while the shell flew |
| `viewSide`, `viewUp` | the player's view at the shot, at the target's range (server replays) |
| `hits`, `hitsExpected`, `hitsBest` | 1 for a hit; the chance this aim hits; the chance with the shell through the target's middle |
| `dispH`, `dispV` | the reading's spread at that range (one standard deviation side to side and up and down, m) |
| `cover`, `coverAt` | 1 when the shell's path as read goes into the ground before the target, and how far out (m) |
| `reason` | for a miss: `aim` (its chance was under 40 % of a perfect aim's), `ground` (path into the ground), `near` (the aim was on; see below) |
| `fromX`, `fromY`, `fromZ` | the muzzle |
| `seconds`, `fall` | flight time; how steeply the shell fell at the target (rad) |

`volley` counts a tank's shots, `shells` is always 1 and the ellipse columns are 0: a tank gun fires one shell.

## Near misses

Each shell whose path as read passed an enemy ground unit's box by up to 10 m, or struck the ground within 25 m
short of its hull, gives a `nearmiss` row for that unit (3DHeat's near-miss rows; the viewer calls up to 2 m, and
5 m on the ground, near by default). One shell can pass several units: its target (`missRole` `target`) and
bystanders. Team-mates' shells and hits never count.

| Column | Meaning |
|---|---|
| `track`, `x`, `y`, `z` | the unit missed, where it was when the shell got there |
| `other`, `fromX`, `fromY`, `fromZ` | the shooter's track and its muzzle |
| `missKind` | `beside`, `over` (above the roof; `impact*` where it came down behind, from the level's ground), `short` (into the ground before the unit; `impact*` that point) |
| `missDistance` | metres: past the box in the plane square to the line of fire; for `short`, on the ground from the hull's edge |
| `missRight`, `missUp`, `missFwd` | where it passed (for `short`: struck), metres from the box's middle in the unit's own hull frame |
| `missPassUp` | `short` only: how far over the box's middle the path would have passed had the ground not been there |
| `closeX`, `closeY`, `closeZ` | that point |
| `burst` | one shooter's shells at one unit with gaps under 20 s: one duel |
| `missNear` | `missDistance` / 2 m (`short`: / 5 m) |
| `missCalc` | 1: the path is this converter's model (gun line and ballistics), not a recorded shell |

The box is a nominal tank (6.5 x 3.3 x 2.4 m) turned by the unit's heading; the path is good to about 1.6 m (the
fitted spread floor above), so shorter distances are not told apart (`selfCheck.aim.nearAccuracy`).

## What helped or hindered the guns

The side file `<match>.influences.parquet` (in the match's `.3dheat`, role `influences`) says what was wrong with a
vehicle when it fired. It is never part of the main table, so it adds nothing to the heat, the event lists or the row
counts. It is read from the parts' health (the `module` rows, [Hits](hits.md)), so a server replay has it for nearly
every vehicle a player drives and your own replay for your own vehicles.

| In the replay, so written | Changes |
|---|---|
| gunner, machine gunner hurt or knocked out | knocked out: the vehicle cannot fire until somebody takes over |
| loader hurt or knocked out | knocked out: slower reload |
| commander hurt or knocked out | (no stated change to the guns) |
| gun (barrel, breech) damaged or knocked out | knocked out: cannot fire until repaired |
| turret drive damaged or knocked out | slower turret traverse |
| optics damaged or knocked out | you see worse |

Each row runs from the moment the part lost health until it worked again (repaired, or a crew member replaced), or
stays open: still so when the vehicle was lost or the file ended. Each life is its own vehicle. The directions are
the ones the game's makers state; the replay and the unit files give no sizes, so none are written.

**Not in the replay** (`selfCheck.influences.notRecorded`): crew skill and crew level, how much a hurt part changes
the aim or the reload, the spread while moving (the speed at each shot is in the table; the game publishes no spread
for it), consumables, and a crew member moving to another seat.

Each row has the main table's `time`, `track`, `player`, `team`, `life`, `uid` and `Vehicle`, and the columns every
3DHeat converter shares (`inflId` = the part and its state, `inflName`, `inflKind` `crew` or `damage`, `inflEffect`,
`inflWhat`, `inflFrom`, `inflTo`, `inflSource`, `inflSizeSource`). The row format's version is in the file's
metadata (`heat3d.influences.version`, now 4).

## How exact it is

Fitted and checked on 104 local battles (14,058 shots with a target, 8,277 hits):

- **The line.** On hits, the line as read passes the hit point with a median 0.01 m side to side; up and down it
  lay 0.09 m low at no range and 0.41 m lower each kilometre, which the converter adds back (muzzle 1.9 m over the
  track point, line lifted 0.41 mrad). What remains is the reading's error: about 0.3 m side to side and 0.45 m up
  and down (half the middle 50 %) from 100 m to 1.5 km, more under 100 m.
- **The ground.** The path is walked in 0.5 m steps against your install's heightmap. Buildings, walls and trees
  are left out: shells go through what can be destroyed, and the replay does not say what already was. A straight
  line to the hit point passed through a building on 662 of 2,026 hits, through the ground on 23. With the ground
  only, 1,725 of 5,781 misses go into the ground, and 481 of 8,277 hits do too (6 %: there the gun pitch as read
  was off).
- **The chance.** Across the line of fire a window of 1.66 times the width the target shows, with a spread of
  1.57 m and 2.18 mrad; up and down a window of 4 times its height with 3.83 m and 5.96 mrad (the replay's gun
  pitch is rough: high or low tells only when off by metres); on a path into the ground 0.86 of that. Fitted on
  one half of the battles it predicted the other half's hits within 2 % and 4 % (4,152 against 4,082; 4,125
  against 3,968), Brier skill 0.36 and 0.14 over the base rate. Even dead on, about one shot in five misses
  (`reason` `near`): it met a building, passed a gap in the target's shape, or the target was another than the
  one named. The replay cannot tell which, and says so.
- **Not in the replay:** the gun's own dispersion (tank guns barely spread: it is far under the reading's error),
  and the size of each vehicle (a nominal tank of 6.5 x 3.3 x 2.4 m is used).
