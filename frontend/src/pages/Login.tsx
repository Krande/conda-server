import { useEffect } from "react";
import { useSearchParams } from "react-router-dom";
import { PageSpinner } from "@/components/ui/Spinner";
import { loginRedirectUrl } from "@/lib/auth";

/**
 * Hands over to the server's sign-in endpoint. That needs a real navigation:
 * the router only knows the app's own pages.
 */
export default function Login() {
  const [params] = useSearchParams();
  const target = loginRedirectUrl(params.get("redirect") ?? undefined);

  useEffect(() => {
    // replace, not assign: with /login left in the history, the back button
    // would return here and be sent straight on to sign-in again.
    window.location.replace(target);
  }, [target]);

  return <PageSpinner />;
}
