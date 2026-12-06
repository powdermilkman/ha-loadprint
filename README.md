# Loadprint

Appliance detection for Home Assistant from a circuit-level power monitor. It
watches every circuit, learns the repeated on/off patterns on each one, and
asks you to name what it finds. Named appliances get an on/off sensor, a power
sensor and an energy sensor you can add to the Energy dashboard.

It is a plain custom integration: no add-on, no TensorFlow, no cloud. The
learning is step detection plus simple clustering, so it runs comfortably on
a Raspberry Pi.

## What it does

* **Step detection on every circuit.** Each change from one steady level to
  another is logged with the size of the jump, any start-up spike the 2 s
  readings catch, and the change in reactive power (from the circuit's voltage
  and current, or a plug's power factor).
* **Learning.** Repeated "on" steps of the same size (and reactive power) on a
  circuit become a signature. Each "off" step is paired with the signature it
  matches, which teaches it the typical run time, energy per cycle and how
  often it repeats. A signature is offered for naming once it has completed
  enough clean cycles (the power returned to where it was before), which
  filters out variable-speed loads that just wander.
* **Across circuits.**
  * Signatures that keep switching on together on different circuits become
    one appliance (an electric furnace's element and its blower, say).
  * *Unmonitored remainder*: mains minus the sum of all circuits is learned
    like an extra circuit, and shown as the **Unmonitored power** sensor.
  * *Plugs*: a smart plug inside a circuit is subtracted from it before
    learning, so the circuit's other loads are easier to split. The plug's own
    loads are learned too, with the plug's name suggested.
  * If a plug keeps reporting more than the circuit it is said to be inside,
    Loadprint raises a repair and learns from the whole circuit instead.
* **Single-appliance circuits** (washer, dryer, dishwasher, range, EV charger,
  water heater) get a **Running** binary sensor, a **Status** sensor
  (idle / running / finished) and a **Run** event entity straight away, with
  no learning. Each profile rides through the appliance's normal pauses.
* **Learning from history.** At setup it replays the recorder's history
  (10 days by default) so candidates show up quickly, then keeps learning live.

## Install

The repository is private for now, so HACS can't install it yet. Copy the
`custom_components/loadprint` folder into your Home Assistant `config/custom_components/`
folder (with the File editor or Samba add-on, for example) and restart Home
Assistant. If the repository is made public later, add it to HACS as a custom
repository of type *Integration*.

Then go to **Settings → Devices & services → Add integration → Loadprint**.

1. **Power sources** is filled in from your Energy dashboard: the grid power
   sensor is the whole-house power, each individual device with a power sensor
   is a circuit, and a device marked as "included in" another is a plug inside
   that circuit. Circuits whose power changes smoothly (a variable-speed heat
   pump) can be excluded from learning; they still count toward the
   unmonitored remainder.
2. **Single-appliance circuits** suggests the washer, dryer and so on from
   the circuit names.

## Live view

Loadprint adds a **Loadprint** page to the sidebar. It shows the whole-house
power and a bubble for everything drawing power right now, sized by watts:

* each named appliance that is on, and each single-appliance circuit that is
  running;
* **Always on**: the house's floor, the lowest minute averages over the last
  day (it needs about 30 minutes of data before it appears);
* **Other**: power on the circuits that isn't a named appliance yet;
* **Unmonitored**: power that isn't on any circuit (mains minus circuits).

The bubbles add up to the whole-house reading. Next to them is a timeline of
recent activity: appliances turning on and off, and runs starting and
finishing.

## Naming appliances

New appliances appear in **Settings → System → Repairs** as
"New appliance found: 57 W on Kitchen", with how long it runs and how often.
Open one to name it or ignore it. At most five are shown at a time; more
appear as you deal with them. To remove a named appliance, delete its device.

## Events for automations

* `loadprint_appliance_started` and `loadprint_appliance_finished`, with
  `name`, `circuit`, `appliance_type`, `duration_min` and `energy_kwh`. For
  example, announce "the dryer's done" when `loadprint_appliance_finished`
  fires with `appliance_type: dryer`.
* Each single-appliance circuit's **Run** event entity, for the automation
  editor's entity triggers.

## Diagnostics

**Settings → Devices & services → Loadprint → ⋮ → Download diagnostics**
gives every signature it has learned, the links between them, the latest
steps, and the candidates waiting for a name. The **Loadprint Status**
sensor shows progress while learning from history.

The `loadprint.reset_learning` action forgets everything (named appliances
included) and starts again, learning from history again by default.

## Limits

* Small electronics blur together into the background level.
* Two similar loads on the same circuit that switch at the same moment can't
  be told apart.
* Variable-speed loads (inverter heat pumps) can't be split into steps.
* The 2 s readings catch only some start-up spikes.

## Development

The detection engine in `custom_components/loadprint/engine/` has no Home
Assistant imports. `tests/test_engine.py` drives it with a small house
simulator (`tests/sim.py`); `tests/ha/` runs the integration in a Home
Assistant test instance.

```
pip install pytest-homeassistant-custom-component
pytest
```
