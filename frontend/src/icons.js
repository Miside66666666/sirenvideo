import { h } from 'vue'

function icon(children) {
  return {
    props: { size: { type: Number, default: 24 }, strokeWidth: { type: Number, default: 2 } },
    setup(props, { attrs }) {
      return () => h('svg', {
        ...attrs, width: props.size, height: props.size, viewBox: '0 0 24 24', fill: 'none',
        stroke: 'currentColor', 'stroke-width': props.strokeWidth, 'stroke-linecap': 'round',
        'stroke-linejoin': 'round', 'aria-hidden': 'true',
      }, children.map(([element, attributes]) => h(element, attributes)))
    },
    inheritAttrs: false,
  }
}

const path = d => ['path', { d }]
const circle = (cx, cy, r) => ['circle', { cx, cy, r }]
const rect = (x, y, width, height, rx = 1) => ['rect', { x, y, width, height, rx }]

export const Activity = icon([path('M22 12h-4l-3 9L9 3l-3 9H2')])
export const ArrowDownToLine = icon([path('M12 3v12m-5-5 5 5 5-5M5 21h14')])
export const ArrowLeft = icon([path('m12 5-7 7 7 7M5 12h14')])
export const ArrowRight = icon([path('m12 5 7 7-7 7m-7-7h14')])
export const BookOpen = icon([path('M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z'), path('M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z')])
export const Check = icon([path('m5 12 4 4L19 6')])
export const ChevronDown = icon([path('m6 9 6 6 6-6')])
export const ChevronRight = icon([path('m9 6 6 6-6 6')])
export const CircleAlert = icon([circle(12, 12, 9), path('M12 8v4m0 4h.01')])
export const Clapperboard = icon([path('M4 9 20 5l-1-3L3 6zm0 0v11h16V9H4zm5-4 3 2m2-3 3 2M4 13h16')])
export const Film = icon([rect(3, 4, 18, 16, 2), path('M7 4v16m10-16v16M3 9h4m-4 6h4m10-6h4m-4 6h4')])
export const Frame = icon([path('M5 9V5h4m6 0h4v4m0 6v4h-4m-6 0H5v-4m4-6h6v6H9z')])
export const Focus = icon([path('M4 8V4h4m8 0h4v4m0 8v4h-4m-8 0H4v-4'), circle(12, 12, 3)])
export const History = icon([path('M3 12a9 9 0 1 1 2.3 6m-2.3-12v6h6m3-5v5l3 2')])
export const ImagePlus = icon([path('M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h7'), circle(9, 9, 2), path('m21 15-3.1-3.1a2 2 0 0 0-2.8 0L6 21'), path('M16 5h6m-3-3v6')])
export const Layers3 = icon([path('m12 3 9 5-9 5-9-5 9-5zm9 9-9 5-9-5m18 4-9 5-9-5')])
export const LoaderCircle = icon([path('M21 12a9 9 0 1 1-9-9')])
export const Maximize = icon([path('M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5')])
export const Pause = icon([path('M9 5v14m6-14v14')])
export const Pencil = icon([path('M17 3a2.8 2.8 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5z')])
export const Play = icon([path('M8 5v14l11-7z')])
export const Plus = icon([path('M12 5v14M5 12h14')])
export const RotateCcw = icon([path('M3 12a9 9 0 1 1 4 7.5M3 5v7h7')])
export const ScanLine = icon([path('M4 8V4h4m8 0h4v4m0 8v4h-4m-8 0H4v-4M7 12h10')])
export const Sparkles = icon([path('m10 3 1.7 5.3L17 10l-5.3 1.7L10 17l-1.7-5.3L3 10l5.3-1.7L10 3zm8 11 1 3 3 1-3 1-1 3-1-3-3-1 3-1 1-3z')])
export const Subtitles = icon([rect(3, 5, 18, 14, 2), path('M6 11h3m3 0h6M6 15h7m3 0h2')])
export const Trash2 = icon([path('M3 6h18M8 6V4h8v2m-9 0v14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2V6')])
export const Users = icon([path('M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2'), circle(9, 7, 4), path('M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75')])
export const Volume2 = icon([path('M3 9h4l4-3v12l-4-3H3zm12 0a4 4 0 0 1 0 6m3-9a8 8 0 0 1 0 12')])
export const VolumeX = icon([path('M3 9h4l4-3v12l-4-3H3zm12 0 6 6m0-6-6 6')])
export const X = icon([path('m6 6 12 12M18 6 6 18')])
