import { permanentRedirect } from "next/navigation";

// Old address of matters and walls; the §17.1 route is /walls.
export default function MattersRedirect() {
  permanentRedirect("/walls");
}
