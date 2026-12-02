import { permanentRedirect } from "next/navigation";

// Old address of the review queue; the §17.1 route is /review.
export default function ReviewsRedirect() {
  permanentRedirect("/review");
}
