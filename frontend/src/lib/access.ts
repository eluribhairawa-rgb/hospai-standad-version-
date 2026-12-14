import type { ModuleId, NavItem, User } from "../types";
import { NAV_ITEMS } from "./constants";

/**
 * Doctor whose patients this login is limited to, or null when unrestricted.
 * Mirrors security.scoped_doctor_name on the backend (which is what actually enforces it):
 * only non-admin employees with job title Doctor and a linked doctor profile are scoped.
 */
/** Nursing staff (job title mentions nurse / matron / ward sister); mirrors nurse_assignments.is_nurse_title. */
export function isNurseUser(user: User | null | undefined): boolean {
  if (!user || user.user_type === "admin" || user.user_type === "super_admin") return false;
  const job = (user.job_role || "").trim().toLowerCase();
  return ["nurs", "matron", "ward sister"].some((k) => job.includes(k));
}

/** Doctor staff (job title is "doctor"); always has access to their scoped RoleDashboard. */
export function isDoctorUser(user: User | null | undefined): boolean {
  if (!user || user.user_type === "admin" || user.user_type === "super_admin") return false;
  return (user.job_role || "").trim().toLowerCase() === "doctor";
}

export function getScopedDoctor(user: User | null | undefined): string | null {
  if (!user || user.user_type === "admin" || user.user_type === "super_admin") return null;
  if ((user.job_role || "").trim().toLowerCase() !== "doctor") return null;
  const name = (user.doctor_name || "").trim();
  return name || null;
}

/**
 * Hospital-wide executive figures (all revenue, collections, beds, every patient's activity).
 * Mirrors deps.can_view_hospital_overview on the backend, which enforces it:
 * Admin and Super Admin, or an employee an admin granted the Analysis module ("analytics").
 */
export function canViewHospitalOverview(user: User | null | undefined): boolean {
  if (!user) return false;
  if (user.user_type === "admin" || user.user_type === "super_admin") return true;
  return Array.isArray(user.module_access) && user.module_access.includes("analytics");
}

/** Visible sub-pages (NAV_ITEMS entries) that belong to a given module. */
export function getModuleSubpages(moduleId: ModuleId): NavItem[] {
  return NAV_ITEMS.filter((item) => item.module === moduleId && !item.hidden);
}

/** True when a module has multiple sub-pages that can be toggled individually. */
export function hasSelectableSubpages(moduleId: ModuleId): boolean {
  return getModuleSubpages(moduleId).length > 1;
}

export function makeSubmoduleKey(moduleId: ModuleId, pageId: string): string {
  return `${moduleId}:${pageId}`;
}

/** True if an entry in module_access is a parent module ID (not a "parent:subpage" key). */
export function isParentModuleKey(key: string): key is ModuleId {
  return !key.includes(":");
}

/**
 * Returns the set of selected sub-page IDs for a module.
 * - If moduleId is not present in moduleAccess, returns an empty set.
 * - If moduleId is present with no "moduleId:*" keys, all sub-pages are selected.
 * - If moduleId is present with one or more "moduleId:*" keys, only those sub-pages are selected.
 */
export function getSelectedSubpages(moduleAccess: readonly string[] | undefined, moduleId: ModuleId): Set<string> {
  const subpages = getModuleSubpages(moduleId);
  if (!moduleAccess || !moduleAccess.includes(moduleId)) return new Set();
  const prefix = `${moduleId}:`;
  const explicit = moduleAccess
    .filter((entry) => entry.startsWith(prefix))
    .map((entry) => entry.slice(prefix.length));
  if (explicit.length === 0) return new Set(subpages.map((item) => item.id));
  const validIds = new Set(subpages.map((item) => item.id));
  return new Set(explicit.filter((id) => validIds.has(id)));
}

/**
 * Updates moduleAccess with the chosen sub-page IDs for a module:
 * - 0 selected -> removes moduleId and all "moduleId:*" keys.
 * - all selected -> keeps only moduleId (compact & backwards compatible).
 * - subset selected -> keeps moduleId plus each "moduleId:<pageId>" key.
 */
export function setSelectedSubpages(
  moduleAccess: readonly string[] | undefined,
  moduleId: ModuleId,
  nextSubpageIds: ReadonlySet<string>,
): string[] {
  const prefix = `${moduleId}:`;
  const base = (moduleAccess || []).filter((entry) => entry !== moduleId && !entry.startsWith(prefix));
  const subpages = getModuleSubpages(moduleId);
  const validSelected = subpages.map((item) => item.id).filter((id) => nextSubpageIds.has(id));
  if (validSelected.length === 0) return base;
  if (validSelected.length === subpages.length) return [...base, moduleId];
  return [...base, moduleId, ...validSelected.map((id) => makeSubmoduleKey(moduleId, id))];
}

/**
 * Checks whether moduleAccess grants a specific visible sub-page inside its module.
 * Callers should also check hasModuleAccess(moduleId) for admin/legacy aliases.
 */
export function hasSubpageAccess(moduleAccess: readonly string[] | undefined, moduleId: ModuleId, pageId: string): boolean {
  if (!moduleAccess) return false;
  const prefix = `${moduleId}:`;
  const explicit = moduleAccess.filter((entry) => entry.startsWith(prefix));
  if (explicit.length === 0) return true;
  if (!hasSelectableSubpages(moduleId)) return true;
  const subpages = getModuleSubpages(moduleId);
  if (!subpages.some((item) => item.id === pageId)) return true;
  return explicit.includes(makeSubmoduleKey(moduleId, pageId));
}

/** Keeps module_access limited to known parent assignable modules and their valid sub-page keys. */
export function sanitizeModuleAccess(moduleAccess: readonly string[] | undefined, allAssignable: readonly ModuleId[]): string[] {
  if (!moduleAccess) return [];
  const assignableSet = new Set<string>(allAssignable);
  const result: string[] = [];
  for (const raw of moduleAccess) {
    if (assignableSet.has(raw)) {
      if (!result.includes(raw)) result.push(raw);
    } else if (raw.includes(":")) {
      const parent = raw.slice(0, raw.indexOf(":")) as ModuleId;
      if (assignableSet.has(parent) && !result.includes(raw)) {
        const subpageId = raw.slice(parent.length + 1);
        if (getModuleSubpages(parent).some((item) => item.id === subpageId)) {
          if (!result.includes(parent)) result.push(parent);
          result.push(raw);
        }
      }
    }
  }
  return result;
}

/** Human-readable summary of module access for employee details. */
export function formatModuleAccessSummary(
  moduleAccess: readonly string[] | undefined,
  allAssignable: readonly ModuleId[],
  getModuleLabel: (moduleId: ModuleId) => string,
): string {
  const list = moduleAccess || [];
  const parts: string[] = [];
  for (const moduleId of allAssignable) {
    if (!list.includes(moduleId)) continue;
    const label = getModuleLabel(moduleId);
    const subpages = getModuleSubpages(moduleId);
    if (subpages.length > 1) {
      const selected = getSelectedSubpages(list, moduleId);
      if (selected.size > 0 && selected.size < subpages.length) {
        const subLabels = subpages.filter((s) => selected.has(s.id)).map((s) => s.label);
        parts.push(`${label} (${subLabels.join(", ")})`);
        continue;
      }
    }
    parts.push(label);
  }
  return parts.join(", ");
}
