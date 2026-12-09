"use strict";
// Presentation only: corpus file names and parse coordinates stay out of every view.
function formatPolicySourceLocation(value) {
  if (!value) return "";
  let source = value;
  if (typeof source === "string") {
    try { source = JSON.parse(source); }
    catch { return /[/\\]/.test(source) || /^[[{]/.test(source.trim()) ? "" : source; }
  }
  if (!source || typeof source !== "object" || Array.isArray(source)) return "";
  const kind = source.provenance_kind;
  if (kind === "catalog_annotation") return "政策目录说明";
  if (kind === "manifest_annotation") return "版本与适用范围整理";
  if (kind === "retained_catalog_snapshot") return "已采原文快照";
  return "";
}
