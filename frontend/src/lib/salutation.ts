export const SALUTATIONS = ["Mr.", "Ms.", "Mrs."] as const;
export type Salutation = "" | (typeof SALUTATIONS)[number];

export function genderForSalutation(salutation: string): "Male" | "Female" | "" {
  const normalized = salutation.trim().toLowerCase().replace(/\.$/, "");
  if (normalized === "mr") return "Male";
  if (normalized === "mrs" || normalized === "ms") return "Female";
  return "";
}

export function splitSalutation(rawName: string): { salutation: Salutation; name: string } {
  const trimmed = (rawName || "").trim();
  const match = /^(Mr|Mrs|Ms)\.?\s+(.*)$/i.exec(trimmed);
  if (!match) {
    return { salutation: "", name: trimmed };
  }
  const key = match[1].toLowerCase();
  const salutation: Salutation =
    key === "mr" ? "Mr." : key === "mrs" ? "Mrs." : key === "ms" ? "Ms." : "";
  return { salutation, name: match[2].trim() };
}

export function formatNameWithSalutation(salutation: string, name: string): string {
  const cleanName = (name || "").trim();
  if (!salutation) return cleanName;
  return cleanName ? `${salutation} ${cleanName}` : "";
}
