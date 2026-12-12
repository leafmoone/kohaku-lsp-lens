import { h } from "vue"

function buildSvg(paths, size) {
  return h(
    "svg",
    {
      class: "kll-icon",
      viewBox: "0 0 24 24",
      width: String(size),
      height: String(size),
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "2",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    },
    paths.map((spec) => h(spec.tag, spec.attrs)),
  )
}

export function iconChevron(expanded) {
  return buildSvg(
    [
      {
        tag: "polyline",
        attrs: { points: expanded ? "6 9 12 15 18 9" : "9 18 15 12 9 6" },
      },
    ],
    13,
  )
}

export function iconCopy() {
  return buildSvg(
    [
      { tag: "rect", attrs: { x: "9", y: "9", width: "13", height: "13", rx: "2", ry: "2" } },
      { tag: "path", attrs: { d: "M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" } },
    ],
    12,
  )
}

export function iconFileCode() {
  return buildSvg(
    [
      { tag: "path", attrs: { d: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" } },
      { tag: "polyline", attrs: { points: "14 2 14 8 20 8" } },
      { tag: "polyline", attrs: { points: "10 13 8 15 10 17" } },
      { tag: "polyline", attrs: { points: "14 13 16 15 14 17" } },
    ],
    13,
  )
}
