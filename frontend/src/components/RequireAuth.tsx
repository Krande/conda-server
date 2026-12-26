import type { ReactNode } from "react";
import { Link, Outlet, useLocation } from "react-router-dom";
import { Button } from "./ui/Button";
import { EmptyState, ErrorState } from "./ui/EmptyState";
import { PageSpinner } from "./ui/Spinner";
import { loginRedirectUrl, useCurrentUser } from "@/lib/auth";

/**
 * Layout route for pages that need a signed-in user. The page isn't mounted
 * until the user is known, so none of its queries run for anyone else.
 */
export function RequireAuth({
  description,
  children = <Outlet />,
}: {
  description: string;
  children?: ReactNode;
}) {
  const { isLoggedIn, isLoading, isUnknown, error, refetch } = useCurrentUser();
  const { pathname, search } = useLocation();

  if (isLoading) return <PageSpinner />;

  // Signing in can't help when the server failed to say who is signed in.
  if (isUnknown) {
    return (
      <div className="space-y-4">
        <ErrorState error={error} />
        <Button variant="secondary" onClick={() => void refetch()}>
          Try again
        </Button>
      </div>
    );
  }

  if (!isLoggedIn) {
    return (
      <EmptyState
        title="Sign in required"
        description={description}
        action={
          <Button
            onClick={() => window.location.assign(loginRedirectUrl(pathname + search))}
          >
            Sign in
          </Button>
        }
      />
    );
  }

  return children;
}

/** Like RequireAuth, for pages that only server admins may open. */
export function RequireAdmin({
  signInDescription,
  description,
}: {
  signInDescription: string;
  description: string;
}) {
  const { isAdmin } = useCurrentUser();

  return (
    <RequireAuth description={signInDescription}>
      {isAdmin ? (
        <Outlet />
      ) : (
        <EmptyState
          title="Admin access required"
          description={description}
          action={
            <Link to="/">
              <Button variant="secondary">Back to home</Button>
            </Link>
          }
        />
      )}
    </RequireAuth>
  );
}
