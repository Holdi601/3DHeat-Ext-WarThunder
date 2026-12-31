# Changelog

## 0.14.0

- **See what was wrong with your tank when you fired.** A hurt or knocked-out gunner, loader or commander, a damaged
  gun, turret drive or sight, from when it happened until it worked again. Needs a newer 3DHeat to be shown; convert
  older matches again to get it.

### Details

- `<match>.influences.parquet` (role `influences` in the .3dheat, row format 4 in the file's metadata), never rows
  of the main table: one row per part and state from the parts' health (`module` rows), each life on its own.
  Directions only where the game's makers state them; no sizes. `selfCheck.influences` names the file and lists what
  a replay does not hold (crew skill and level, how much a hurt part changes the aim, the spread while moving,
  consumables).
- The side file is written also when nothing was wrong (no rows): it says the battle was read for influences, so
  3DHeat says nothing affected a shot rather than that the game's recordings hold none.

## 0.13.0

- **See why a tank shot missed.** For every main gun shot: where the gun pointed, where the shell went, and whether
  the aim or the ground was the reason. Needs 3DHeat 0.3.0 to be shown; convert older matches again to get it.
- **See the shells that narrowly missed you.** How far they passed or how short they fell, on which side, and who
  fired them.
- **See what each hit broke, and when you could drive and shoot again.** Convert older matches again to get it. Your
  own replays hold this for your own vehicles, server replays for nearly everyone's.
- **Trees and bushes look like the game's.** They have their bark and leaves instead of plain colours. Extract your
  maps again to get this.
- **Every conversion tells you whether it is complete.** It looks for missing players, impossible positions, missing
  kills and a missing end, and says what is not right.
- **Coming from 0.12.0 or older:** updating inside the old program does not work on Windows. Close it, click the
  file that ends in `windows-x64.zip` under **Assets** on this page, unpack it into a new folder and start it from
  there. Your settings stay. You do this only once: after that, updates install themselves. If you use the 3DHeat
  app, it updates its tools for you.

### Details

- Every conversion checks itself: are all people of the replay there, inside the map, moving at a plausible speed,
  for the whole length, with their kills and the winner? The answer, `good` or `incomplete` with the reason, is in the
  table's footer (`heat3d_check`), in the match document (`selfCheck.check`) and on one `HEAT3D_CHECK` line per file
  (https://github.com/Holdi601/3DHeat/blob/main/docs/converters.md#the-verdict).
- `recorder` in the match document: the player whose own recording this is, by the name in the rows.
- `selfCheck.completeness` counts every kind of packet (read, kept whole, lost), and a chat packet that does not parse
  is kept whole in the messages sidecar instead of being dropped.
- Near misses: a `nearmiss` row for each enemy ground unit a tank shell's path passed by up to 10 m, or struck
  the ground within 25 m short of: where the unit was, how far and on which side in its own hull frame
  (`missRight`, `missUp`, `missFwd`), beside / over / short with the impact point and how high the path would have
  passed (`missPassUp`), target or bystander, the shooter, and duels (docs/aim.md#near-misses).
- Aim and shells: every tank main-gun shot gets a `salvo` row (the gun's line from hull, turret and gun, the
  enemy it was fired at, where the shell passed it, the target's lead and turn, the chance this aim hits) and an
  `impact` row where it ended. Each path is checked against the level's ground from the install's heightmap
  (`cover`, `coverAt`); a miss is the aim's, the ground's, or not explained by the aim (`reason`). Muzzle height,
  line lift and the hit chance are fitted on 104 battles and checked on halves the fit had not seen
  (docs/aim.md). The viewer's Aim & shells window shows them.
- What each hit damaged, part by part: the health of every part of a vehicle over time is read (server replays: nearly
  every player's vehicle; your own replays: your own vehicles). A `shot` lists the parts it damaged with the per cent
  each had left (`damagedParts`, `damagedHealth`), or says that it damaged none (`damagedFrom` `health`); new `module`
  rows say when a part was damaged, knocked out and when it worked again (`moduleState`, `partHealth`)
  (docs/hits.md#part-health-and-repairs).
- `repair` rows are repairs only: the message every vehicle gets as it spawns no longer counts as one.
- An extract that writes an empty or broken .glb (or any other empty file) is no longer recorded as
  installed: the map fails with "<file>: empty or broken glTF, not installed", and the status shows such a
  file already in the levels folder as `changed`, so the program offers to extract it again.
- The game's Oodle library is opened without its own folder in the search for the runtime it needs: Arm versions lie
  beside it, and a process that got one of those could fail or stop.
- Several replays in one run: the game's model packs are looked through once, not again for every replay.
- A battle converts with about a third less CPU time (three ground battles: 62 s to 37 s, 48 s to 34 s, 47 s
  to 33 s), with the same table: the table is built from each row's own columns, a unit's place at a moment is
  found without listing its samples again, a ground unit's repeated position change is unpacked once, and single
  bits are read straight from their byte.
- Textures shrunk from their mip levels keep their colour where alpha is 0 or low: each channel is resized on
  its own (Pillow weights an RGBA picture's colour by its alpha, which darkened textures that keep gloss or a
  mask there).
- Instanced trees, bushes and objects are drawn in their own pictures: every mesh level of a kind carries its
  materials' textures (one glTF primitive per picture, leaves and other cut-outs as alpha masks drawn from both
  sides, tiling pictures with a repeating sampler), not only the colour under each vertex. Close up a tree is its
  bark and leaf cards instead of a grey shape. Pictures the baked buildings use are written once and shared.
- Levels and content made before 0.13.0 count as outdated, so the program's extract makes them again.
- A check for new maps reads a game's item lists and hashes its big archives again only when the game or the tool changed,
  and no longer holds the PC up while it runs.

## 0.12.0

- Levels keep the game's own detail for placed objects (`--objects-mode instanced`; by default, `mixed`, for trees
  and bushes): each object type is written once in its whole LOD chain (the game's LOD0 down to its coarsest, and a tree's crown glyph where the game shows an impostor), every
  placement an instance (`props:<level> <object>`, `plants:<level> <object>`: glTF `EXT_mesh_gpu_instancing`,
  `extras.lods`, `extras.lodDistances` = the game's LOD ranges). The 3DHeat viewer draws each placement at the LOD the
  game would at that distance; its Level detail: Full shows LOD0 everywhere. Before, one LOD per type was chosen to
  fit a triangle budget (on a town map mostly LOD2-3, every tree a crown). Vertex colours come from each material's
  texture under the vertex. Mirrored placements get a kind of their own; stretched ones their exact rows (`_ROW0..2`).
- `--detail` defaults to `high` (ground every heightmap sample in the middle of the tank map, all generated plants).
- `--objects-mode mixed` (default) writes trees and bushes instanced and buildings the old way: the 3DHeat viewer
  draws instanced kinds solid and untextured, not with the see-through look its heat views give structures, so
  buildings wait for that (their kinds carry `extras.drawAs = "structure"`). `--objects-mode baked` keeps the
  old way for everything (one LOD within `--max-object-triangles`, textured parts).

## 0.11.0

- Every match is named by what it is: `<Map>/<Map>_<Mode>_<Type>[_<Event>-<Year>][_<TeamA>-vs-<TeamB>]_[<date>-]<id>`, for example
  `Finland/Finland_Conquest_Realistic-Ground_2026-11-13-2b315cb7003adc4f-client.3dheat`. Sorted by name, the matches that belong together
  stand together, so a group is picked and loaded in one go. `_` stands only between the fields; what a file does not say is
  `unknown-mode` or `unknown-type`, never a guess; event and teams are there only when the file names them.

## 0.10.0

- Explosions are written once: a server's replay holds nearly every other one twice, the same message one after the
  other (45 of 100 rows over 43 battles). `selfCheck.packets` counts them as `explosions sent twice`.
- New column `effect` on `explosion` rows says what burst: `autocannon` (a 12.7 to 40 mm round, more than half of
  them), `shell`, `heat`, `artillery`, `artillery_ranging` (the battery's four smoke shells), empty where the game's
  effect number is not known; `flak` on `flak` rows. `calibre` is filled too where one unit stood on the shell's line
  and only one calibre of its guns bursts that way (`selfCheck.bursts` counts them). 3DHeat draws each burst as big as
  what burst; battles converted before are drawn by their effect numbers, without converting them again.

## 0.9.1

- Client replays name the rail wagons and trams a level places: such a replay gives each of them its own
  `unit_loader` entity without a vehicle, and the level's scene units were matched only to tracks without any
  entity (as server replays have them), so they stayed nameless `unit_loader` rows drawn as one kind of wagon. Now
  they get their class (freight car, low freight car, tank wagon, hopper, tram), kind `train`, and keep only the
  samples that move them. Replays converted before 0.9.1 name rail wagons only after converting again.

## 0.9.0

- Objects in levels are textured: every placed object's surfaces that one colour map stands for are drawn with
  it (`structure:<level> buildings <texture>` / `trees <texture>`, one part per image, at most 512 pixels a side),
  through the object's own texture coordinates; tiling ones get a repeating sampler. Leaves, fences and nets are
  cut out by alpha (MASK). Glass, decals, room interiors and crowns keep their colours. `--no-texture` leaves
  both the ground and the objects without images. The level's JSON says how many parts, triangles and images
  (`parts.objects.textured`).
- Textures whose lower mip levels the game makes when it loads them (most object and vehicle textures: the pack
  holds the top level alone) are read at any size: a smaller one is the top level scaled down. Before, asking
  for a small level of such a texture failed, so those materials' colours fell back to the shader's default.

## 0.8.1

- Trees of the 2.61 builds: a tree's trunk and its leaves share one vertex buffer at the same stride, but the
  leaves store their positions in another layout (half floats) than the buffer declares. Read as declared, the
  leaves of a map's trees landed up to millions of kilometres away, so the map's bounds spanned 100,000 km and
  3DHeat could not frame it. Each element is now read in the layout that keeps it inside its object's box; the
  "broken vertex" trees of 0.7.0 were the same leaves and now keep their triangles.
- A level never carries a vertex that is not finite or lies farther out than any level reaches, nor a
  triangle with a corner twice: such triangles are left out before the level is written (`trianglesDropped` in
  the level's JSON says how many, by part).

## 0.8.0

- Every row says which side of the map its team plays (`mapSide` 1 / 2, `mapSideFrom`): side 1 is the same side of a map in every battle, while `team` 1 starts on either - the same team assignment in Excel, Python or 3DHeat. The rule is the one every 3DHeat converter shares ([Map side](https://github.com/Holdi601/3DHeat/blob/main/docs/map-side.md)): the players' vehicles' first positions are the teams' spawns, the line between them is the one through the mission's spawn areas the battle used (where the install has the mission file), held pointing north, or east within 22.5 degrees of east-west, and the team whose spawn lies first along it (the south team, or the west) is side 1. Checked in `selfCheck.mapSide`.
- Objectives without the mission file: an install without `mis.vromfs.bin` gave no spawn areas, so the objectives kept the mission's own team numbers even where the battle had the sides the other way round (`swapped` always false). The objectives the replay itself names by side (`t1_airfield`, `t2_helipad`...) now decide the swap, each voting for the team whose players started nearer to it; `selfCheck.objectives.teams.from` says which (`spawns`, `named objectives`, `none`).

## 0.7.0

- Levels of game builds 2.61 and later: their land is read from the rendered land mesh (the finest LOD of every
  cell), as the levels no longer carry the land ray tracer the extractor read until now. Air maps, naval maps
  and the older ground maps without a heightmap failed with "no heightmap and no land mesh"; they extract again,
  and the heightmap's surroundings out to tens of kilometres are back on the others.
- Maps: only the levels a multiplayer mission is played on (from the install's missions). Hangar scenes, the test
  drive and test flight ranges, tutorial and unused levels are no longer listed as new maps.
- Content beside the maps (`status` / `extract --content` / `extract content:<id>`): the catalogue
  (`catalog.json`: vehicles, soldier squads, weapons, rounds, soldier equipment such as drones, grenades, launchers
  and supply boxes, and modifications such as scopes, vests, belts and upgrades) and the ranges catalogue
  (`ranges.json`). `status` reports the install's items that the catalogue does not have yet, by kind.
- A game file rewritten within the same second as its extract record is compared by its content.
- Levels with a tree whose mesh carries a broken vertex no longer fail with "the mesh has vertices that are not
  finite": the triangles at that vertex are left out, as the game draws them as nothing.

## 0.6.0

- `plugin.json`: the manifest 3DHeat's Games page reads to know what this tool does, which games it is
  for and how to call it. The release archive carries it and the tool's icon (`icon-64.png`) beside the
  program.
- The shared app (3DHeat extractor kit) with new-content detection: `status --json` reports content
  entries and the install's new items beside the maps, and `check-new [--json] [--auto-extract]` is the
  unattended check that skips the game while it runs or updates and extracts only what is new (never
  replaces files).
- Outputs made before the extract record (`.heat3d-extract.json`) existed are no longer all called
  outdated: when every output is newer than the game files it was made from it counts as current
  (`"untracked": true` in `status --json`), otherwise outdated.
- Matches converted by 0.5.0 stay current (`currentFrom` in `plugin.json`): this release does not
  change the converted output, so 3DHeat does not convert them again.

## 0.5.0

- Aircraft and ship hits get their ammunition (the killing round, missile, bomb or torpedo by name, the calibre of
  the others, the belt an aircraft's gun fired) and the modules each hit destroyed; replays of game version 101404
  name the parts they hit.
- An aircraft's weapons are read from its flight model's weapon slots, a ship's from its unit file: a kill names
  its round (`ap_i_ball_M8`, `frag_i_t`) or its missile, bomb or torpedo (`su_r_77_1`, `de_sc500`), which names
  the killing hit; other hits get a calibre from their signature among the unit's guns, from its guns that fire
  bursting rounds (a burst hit when the unit launched nothing in the two minutes before) or from its one calibre
  of guns. `ammoBelt`: the belt (`default`, `50cal_universal` ...) where the rounds the shooter's kills name are
  in one belt only. See [Ammunition](docs/hits.md#ammunition).
- The modules a hit destroyed (0xF118) go on the hit: `destroyedParts`. A unit that gets no lists of damaged
  parts (aircraft) has them as its `damagedParts`, `damagedGroups`, `crewDamaged` too (`damagedFrom`
  `destroyed`); new part groups `airframe`, `controls`, `rotor`, `gear` for aircraft parts.
- Older game versions' part numbering: replays of game 101404 number the game's parts lower than today's install
  (names were put in between since). Such a replay is now named by a kept copy of that version's
  `aces.vromfs.bin` where this machine has one (the converter keeps one per game version in
  `~/.cache/heat3d-wt/archives`, `HEAT3D_WT_ARCHIVES`), else by the table of where the names were put in; the
  fires tell which fits (`selfCheck.damageParts.gameNumbering`: `named`, `numbering`, `tried`). `hitPartNumber`
  is the struck part's place in your install's list.
- Files converted before 0.5.0 need converting again for these columns.


## 0.4.0

- Its own icon: the 3DHeat cube with a text badge for its game (letters in 3DHeat's colours), as the
  program, window, taskbar and docs icon.
- A new window: the 3DHeat look in dark and light (follows the system, switchable), the logo and
  icon, sharp at any display scaling. Four steps: find the game (each requirement with its fix),
  choose (maps ticked when there is something to do, filters, search; jobs with their fields
  inline), work (progress, time left, cancel), done (open in 3DHeat, open the output folder, and
  for a failure what went wrong and what to do, copy details, report a problem).
- No console window on Windows: the program is a window program. From a terminal it still prints
  as before; `heat3d-warthunder-cli.cmd` beside it waits for it in a terminal and passes its exit code.
- The update offer in the same look: Update now / Later / Skip this version, and "Update
  automatically" from the dialog.
- CI draws every page and dialog of the window (on Linux under a virtual display) and checks the
  Windows build is a window program.
- `heat3d-warthunder convert <replay>... -o <out> [--progress-json]` and `heat3d-warthunder info <replay> --json` (what the
  replay says about its match, read from its header without converting it), the same verbs in every
  3DHeat replay reader; the old command lines work as before.
## 0.3.1

- Hits are keyed: `hitKey` (`shooter:kind:number`) names a hit in every message about it. See
  [Hits](docs/hits.md#hit-keys).
- The projectile at the hit, for hits that went into the vehicle: `shellSpeed` (m/s, recorded), `shellPointX/Y/Z`
  and `shellDirX/Y/Z` (world), `shellLocalX/Y/Z` and `shellLocalDirX/Y/Z` (the vehicle's frame), `shellValue` (raw).
- What came after a hit: `after_hit` rows (`afterHitMessage`, `afterHitFlags`, `afterHitValue`, `afterHitCount`),
  kept as sent; the first is also on the shot row.
- The parts each hit damaged: `damagedPartIds`, `damagedParts` (crew members, ammunition racks, engine, breech,
  tracks ...), `damagedGroups`, `crewDamaged`, `ammoDamaged`; a list without a hit is a `parts_damaged` row. The
  names come from the vehicle's unit file and damage model in your install, read while converting. Fires get
  `firePart` and `fireNode`, destroyed modules `partName` and `partGroup`, hits `hitPartName`. The game's names
  (`hitPartName`, `fireNode`, `partName`) are written only where the replay's fires show it numbers the parts as
  the install does (an older game version does not; `selfCheck.damageParts.gameNumbering`).
- Ammunition: `ammoSource` (`recorded`, `slot`, `speed`, `slot-speed`, `candidate`, `speed-calibre`, `calibre`,
  `default`) and `ammoConfidence` say where `ammoName`, `ammoType` and `calibre` come from. The killing hit is named
  by its kill even without a loaded slot; a hit's recorded speed picks the one shell of the weapon that fits it
  (`ammoSpeedError`), and names its slot when its slot's hits agree; a weapon with one shell of what the hit did
  names it. Machine-gun belts' rounds are listed by type.
- The ranges catalogue lists every shell of a weapon, its modifications' too, with its static data: mass, calibres,
  drag, explosive, presets, armour power table, de Marre coefficients.
- Files converted before 0.3.1 need converting again for these columns.

## 0.3.0

- A standalone program for Windows, Linux and macOS (no Python needed), built by CI with a `SHA256SUMS` file.
  Without arguments it opens a window: what is found and what is missing (install, Oodle library, disk space),
  the levels folder, the levels as new / changed by a game update / extracted by an older version / up to date,
  extraction of the picked ones one at a time, replay conversion, and updates.
- Each extracted level is recorded in `<levels>/warthunder/.heat3d-extract.json` (extractor version, game build,
  size and SHA-256 of its game file), so new levels from a game update are found and only those extracted:
  `status --json`, `extract --new` / `--changed` / `--outdated` / `<level>...`, `--progress-json`.
- Updates ask first (update now / later / skip this version) unless automatic updates were chosen
  (`--auto-update`, the window's checkbox, or `HEAT3D_AUTO_UPDATE=1`).
- The install is also found in Steam libraries on Linux (native, flatpak, Steam Deck) and macOS, and in the
  launcher's folders there; a native Oodle library from such an install is used for levels.

## 0.2.6

- 0.2.5 stopped a conversion when a level file was there but could not be decoded (no Oodle library, as on
  Linux). A level that cannot be read is now skipped, and the packed heights' offset comes from the replay alone.
- A level's heightmap is decoded once and kept (16-bit steps over the level's height range) in the folder
  `HEAT3D_WT_HEIGHTS` names, by default `~/.cache/heat3d-wt/heights`, named by the level and its file size. Kept
  heightmaps are read without decoding, so a machine without the Oodle library can use those decoded elsewhere.

## 0.2.5

- Ground units' packed heights: the offset that places them (a level whose packed heights count from its water
  level, by 7, -10, 25, -100 or -1,493 m, for example) is now measured against the level's heightmap from your
  install: the median of the ground height less the packed height over the battle's packed ground samples, taken
  when at least half of them agree with it within 1 m. On 15 server battles of 9 levels the packed samples lie on
  the heightmap within 0.1 m (10th to 90th percentile) once it is added. Only the heightmap's block of the level
  file is read.
- Without the level (or when its heightmap does not agree), the offset from units seen both as floats and packed
  is taken only when at least five such pairs agree within 2 m. Before, three pairs were enough whatever their
  spread, so a battle could be placed several metres above or below the ground, or left 1,493 m off where too few
  pairs were seen.
- `selfCheck.packedGroundHeight` says how the offset was found (`method`: `heightmap`, `pairs` or `none`) and holds
  the heightmap's measurement (`heightmap`: samples, median, share that agrees).
- Files converted before 0.2.5 may need converting again for their ground units' heights.

## 0.2.4

- Server replays of game versions before 101421 (before about 11 November 2026): a ground unit's hit point is a
  16-bit fraction of 20 m there, not 50 m. 0.2.3 read every replay at 50 m, so on these older replays the points
  lay 2.5 times too far from the vehicle's origin. The range now follows the replay's game version: 20 m before
  101421, 50 m from 101421 on. Replays of 101421 and later convert as in 0.2.3.
- Files of replays before game version 101421 converted with 0.2.3 need converting again for their hit points.

## 0.2.3

- Server replays: hits on a damage-model part with a one-byte number (parts 0-63, about one hit in ten, most of them
  hull front, side and top plates) had their hit point read one byte late, so `hitLocalX/Y/Z`, `targetX/Y/Z`
  and the shot direction of those hits were wrong. The part is now read as one or two bytes and the point after
  it. `hitPart` holds the part as sent: one byte for those hits, so `hitFlag` is 0 there. See
  [Gunfire](docs/hits.md#gunfire).
- Server replays: a ground unit's hit point is a 16-bit fraction of 50 m, not 20 m (a step of 1.5 mm). Read at
  20 m, the points lay 2.5 times too close to the vehicle's origin. Checked against the vehicles' own damage-model
  parts, which each hit names: on six sample ground battles the points now lie on the surface of the part hit
  (median distance 1 mm). Within 0.5 m of the part hit: one-byte hits 0 % before, 99.8 % now; two-byte hits 6 %
  before, 67 % now. Ground hits kept in the vehicle's frame are still those within 6 m of its origin.
- Files converted before 0.2.3 need converting again for their hit points.

## 0.2.2

- `heat3d-wt-level layouts`: each level's game-mode layouts from the multiplayer missions of your install, as
  `<level>.layouts.json` beside the level: capture zones, battle areas, excluded ground and spawn kill areas (out
  of bounds), spawn points, airfields, helipads, bases and bombing targets, per mission and difficulty, with
  battle-rating tiers as stages. Docs: [Levels](docs/levels.md#game-mode-layouts).

## 0.2.1

- Server replays of game version 101421 on (November 2026): tank turrets are read one bit later in the ground
  state. Read at the old place, every turret's yaw was unrelated to where its player aimed (a median of 88
  degrees apart), and held to its drive the turrets kept turning. Now they follow the aim as on older replays
  (median under 1.3 degrees on the samples, every hit's shot line within 3 degrees for 99 % of hits or more).
  Older replays are read as before. Files of such replays converted before 0.2.1 need converting again.
- Server replays: `viewYaw` / `viewPitch` for every unit whose player sends a camera (0xF0CC), not only tanks:
  aircraft, helicopters, ships, and a scout's drone. In a targeting camera (mode 21) the camera's own
  direction, which follows what the drone's or pod's camera looks at (within half a degree of the sight point);
  `selfCheck.unitCameras.withDirection` counts them.

## 0.2.0

- Server replays: each player's camera per unit (0xF0CC): `zoom` and `cameraMode` on unit rows (the gunner's
  sight steps, a targeting camera). Aircraft and helicopters: their sensors from each flight entry - `sensors`
  (slots on or off), `sensorModes` (raw), `sensorContacts`, `sensorLocks`, the optical sensor's tracked point
  (`opticX/Y/Z`), the locked target's (`lockX/Y/Z`) and where the sight or pod looks (`sightX/Y/Z`).
- `heat3d-wt-ranges` (also `heat3d-wt-replay ranges`) builds a catalogue from your own installation: each
  weapon's least, best and most range (shells, missiles with their launch tables, bombs, torpedoes), each
  vehicle's weapons, sights (zoom, thermal generation, night vision) and sensors (radars, IRST, warners,
  laser rangefinders), for the viewer's engagement ranges, view cones and sensor sectors.
- Server replays say who won: the team whose tickets are 0 at the end lost (checked against every client
  replay with a status). Every row carries the viewer's outcome columns: `won`, `matchWon`, `round` (1) and
  `roundEndReason` (`destruction`, `capture`, `tickets`, `time`); the match document's `result` adds
  `source` and `endReason`.
- `heat3d-wt-level extract --help`: the object budget's fallback is named
  as it works (a crown or the collision shape, then left out; never a box).
- Documentation: a page for beginners, plain openers, the match document's
  battle keys, a completeness section, generated reference pages, no real
  level names or replay figures; the README is a short overview.

- One `.3dheat` file a battle by default; `--loose` for separate files.
- Who won, where the replay says; Silver Lions and research points per
  event, priced from your install.
- Bombs without flight records fall from their release to their impact.
- Turrets held to their drive and set to each main-gun shot.
- Server replays: every player named, real turrets, game modes,
  objectives, trams; zips read.
- Ammunition, hit outcomes and calibres on shot rows; vehicle fires.
- Hits in the victim's own frame; the recorded camera; clean ends of
  tracks; AB/RB/SB in file names.
- Levels: render meshes, generated forests and towns, land-class colours.
- Installs with one pip line from the release zip, no Git needed; a pip install knows its version and updates itself with pip when a newer release is out.
- README: a quick start for new users.

## 0.1.0

- Every unit's track with vehicle, team and player; weapons in flight;
  kills, hits, destroyed modules and launches where they happened.
- Cockpit instruments, flight entries, player statistics, weapon names; the
  dead-reckoning smoother; each unit held to its own pace.
- Levels from your install (`heat3d-wt-level`).
- Nothing lost: every message and packet not read is kept in a sidecar.

## Docs

Where each feature is documented:

| Feature | Page |
|---|---|
| installing, names from your install, updates | [Installing](docs/installing.md), [Before you start](docs/before-you-start.md) |
| converting, options, `--loose`, messages, exit status | [Converting replays](docs/converting.md), [Command reference](docs/cli-reference.md) |
| `.3dheat` file, file names, coordinates | [Output files](docs/output-files.md) |
| every column | [The table](docs/table.md), [Column list](docs/columns.md) |
| mission, players, units, kills, weapons, scoreboard, results, who won | [The match document](docs/match-document.md) |
| sidecars, counts | [Sidecars and completeness](docs/sidecars.md) |
| levels (`heat3d-wt-level`) | [Levels](docs/levels.md) |
| what is read and how it was checked; track cuts, bombs without flight records | [How it reads a replay](docs/how-it-reads.md) |
| cockpit instruments, flight entries, statistics, smoother, attitude | [Aircraft](docs/aircraft.md) |
| turrets, camera, ends of tracks, battle mode | [Ground units and camera](docs/ground.md) |
| gunfire, hit outcomes, ammunition, vehicle fires | [Hits, gunfire and fires](docs/hits.md) |
| Silver Lions, research points, who won | [Economy](docs/economy.md) |
| capture zones, airfields, spawns, trams | [Objectives](docs/objectives.md) |
| what it reads, sources, tests, licence | [Terms and licence](docs/terms.md) |
| releasing | [Maintaining](docs/maintaining.md) |
