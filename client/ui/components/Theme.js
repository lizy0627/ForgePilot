.pragma library
// Neutral layers, interaction and semantic colors are kept independent.
// In particular, a selected change must never look like an added line.
var background = "#111218";
var sidebar = "#16171f";
var panel = "#1d1f29";
var raised = "#262936";
var input = "#151720";
var hairline = "#2a2d39";
var border = "#393d4c";
var controlEdge = "#505566";
var fieldEdge = "#6c7389";
var text = "#f1f2fa";
var secondary = "#c5c8d8";
var muted = "#a2a7bc";
var disabledText = "#9297ab";
var disabled = "#242631";
var hover = "#303341";
var pressed = "#20222c";
var accent = "#b8b5ff";
var accentFill = "#aba7ff";
var accentHover = "#c3bfff";
var accentPressed = "#9691ed";
var accentSubtle = "#2b2b45";
var accentBorder = "#7876b1";
var selectedHover = "#393957";
var selectedPressed = "#232339";
var onAccent = "#171531";
var selection = "#474477";
var success = "#76dfb2";
var successFill = "#19362f";
var info = "#81c8ff";
var danger = "#ffa6ae";
var dangerFill = "#42252f";
var dangerHover = "#542c39";
var dangerPressed = "#361e27";
var dangerBorder = "#98505e";
var warning = "#ffca84";
var purple = "#d5aeff";
var silver = "#d3d6e4";
var greenMuted = "#a3d9ca";
var focusRing = "#c1bfff";
var shadow = "#090a10";
var scrim = "#ac070810";
var scroll = "#686f85";
var transparent = "transparent";

var fontFamily = "Microsoft YaHei UI";
var fontMono = "Consolas";
var fontSizeXs = 11;
var fontSizeSm = 12;
var fontSizeMd = 14;
var fontSizeLg = 17;
var fontSizeXl = 22;

var spaceXs = 4;
var spaceSm = 8;
var spaceMd = 12;
var spaceLg = 16;
var spaceXl = 24;
var radiusSm = 6;
var radiusMd = 8;
var radiusLg = 14;
var controlHeight = 38;

var railWidth = 248;
var fast = 110;
var settle = 160;
function motionEnabled(window) {
    return !!window && !window.reduceMotion;
}

var brandMark = Qt.resolvedUrl("../../assets/forge-mark.svg");

function icon(name) {
    return Qt.resolvedUrl("../../assets/fluent/" + name + ".svg");
}

function buttonFill(control, role) {
    if (!control.enabled) return disabled;
    if (role === "primary") return control.down ? accentPressed : control.hovered ? accentHover : accentFill;
    if (role === "danger") return control.down ? dangerPressed : control.hovered ? dangerHover : dangerFill;
    if (role === "selected") return control.down ? selectedPressed : control.hovered ? selectedHover : accentSubtle;
    if (control.down) return pressed;
    if (control.hovered) return hover;
    return role === "flat" ? transparent : raised;
}

function buttonBorder(control, role) {
    if (!control.enabled) return transparent;
    if (control.visualFocus) return focusRing;
    if (control.down) return role === "danger" ? danger : accent;
    if (role === "selected") return transparent;
    if (role === "danger") return dangerBorder;
    if (control.hovered) return role === "primary" ? focusRing : role === "flat" ? transparent : controlEdge;
    return role === "secondary" ? border : transparent;
}
