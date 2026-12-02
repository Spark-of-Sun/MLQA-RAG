import { permanentRedirect } from "next/navigation";

// Old address of organization governance; the §17.1 route is /governance.
export default function OrganizationGovernanceRedirect() {
  permanentRedirect("/governance");
}
