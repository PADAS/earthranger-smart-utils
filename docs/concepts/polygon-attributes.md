# Polygon attributes

A SMART attribute of type `POLYGON` holds a shape a ranger drew: a cleared
field, a burnt area. EarthRanger stores a shape as the event's geometry, not
as one of its fields. This page says how the attribute maps.

## The event type

`datamodel` builds a v2 event type with `geometry_type: "Polygon"` for a
category that has an active `POLYGON` attribute, its own or an inherited one.
The attribute gets no field in the event type's schema.

A category whose `POLYGON` attribute is inactive stays a point type. So does a
category that turns off a `POLYGON` attribute it inherits.

With a configurable model in consolidated mode, one event type holds every
variant of a category. It is a polygon type when any variant has an active
`POLYGON` attribute.

v1 event types are not changed: a `POLYGON` attribute is handled only for v2.

### A site that already has the event type

EarthRanger takes a location only on an event of a point type, and a geometry
only on an event of a polygon type. So the geometry type has to be right
before the events are imported.

- On a site without the event type, the push creates it as a polygon type.
- On a site that has it as a point type, the push counts it as a difference
  (`other` in `event_type_differences`). A push that updates event types
  sends `geometry_type: "Polygon"`. A `--mode create-only` push leaves the
  type as it is.

EarthRanger's admin does not let you change an event type's geometry type
after the type is created. The push changes it through the API. Events the
type already has are not changed: each keeps its location and has no
geometry. It is simpler to make the change before the type has events, so
that all of its events are polygons.

## The events

`patrol-preflight` reads each event type's geometry type from the site.
`import-patrols` uses what the site says, not what the bundle says.

For an event of a polygon type:

- The event has no `location`. It has a `geometry`: a GeoJSON Feature with the
  polygon's outer ring. EarthRanger keeps the outer ring only, so a hole in
  the SMART polygon is left out.
- A SMART shape made of several polygons becomes a FeatureCollection, one
  Feature per polygon.
- The Feature's properties carry `smart_synthetic: false`, and SMART's own
  `smart_area` and `smart_perimeter` when the bundle has them. These are
  SMART's own figures: the area in km² and the perimeter in km. For a shape of
  several polygons the figures are of the whole shape, and `smart_parts` says
  how many polygons it has.
- The event's details keep the waypoint's position under
  `smart_.waypoint_location` (`longitude`, `latitude`).

### An observation with a point only

Older SMART data often has observations of such a category with no polygon,
only the waypoint's position. A polygon event type cannot take a point, so the
import draws a small triangle around the position:

- an equilateral triangle, centred on the waypoint, 10 m from the centre to
  each corner;
- marked with `smart_synthetic: true` in the Feature's properties;
- marked with `smart_.synthetic_geometry: true` in the event's details, next
  to `smart_.waypoint_location`, which holds the true position;
- with the reason in `smart_.synthetic_geometry_reason`: `no_polygon` when
  SMART recorded a point only.

To find the drawn triangles later, filter on either marker.

### A SMART shape that is not a polygon

SMART exports hold a few shapes with too few points: a line there and back,
or a single point. A polygon needs three distinct points. A ring with fewer,
or with fewer than four positions once closed, is treated as no polygon. The
event gets the triangle around the waypoint, and the reason is
`not_a_polygon`.

A ring whose last position is not its first is closed by the import.

`patrol-preflight` lists both kinds in one warning, per category: how many
observations have a point only, and how many have a SMART shape that was not
a polygon. `import-patrols` counts the second kind in
`events_polygon_synthetic_not_a_polygon`, which is part of
`events_polygon_synthetic`.

An observation with no polygon and no position is imported with no geometry
and no location.

### When the site's event type is a point type

The event is imported at the waypoint's position, as before, and the polygon
is left out. `patrol-preflight` warns about it and lists the categories with
the number of observations. `import-patrols` counts them as
`events_polygon_left_out`.

The import also counts `events_polygon` (events with SMART's own polygon) and
`events_polygon_synthetic` (events with a drawn triangle).

A waypoint with several observations still gets its parent collection event at
the waypoint's position.
