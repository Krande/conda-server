import { Routes, Route } from "react-router-dom";
import Layout from "./components/Layout";
import { RequireAdmin, RequireAuth } from "./components/RequireAuth";
import Home from "./pages/Home";
import Channels from "./pages/Channels";
import ChannelDetail from "./pages/ChannelDetail";
import PackageDetail from "./pages/PackageDetail";
import Tokens from "./pages/Tokens";
import Profile from "./pages/Profile";
import About from "./pages/About";
import Admin from "./pages/Admin";
import AdminAudit from "./pages/AdminAudit";
import Login from "./pages/Login";
import NotFound from "./pages/NotFound";

export default function App() {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<Home />} />
        <Route path="channels" element={<Channels />} />
        <Route path="channels/:channel" element={<ChannelDetail />} />
        <Route
          path="channels/:channel/packages/:name"
          element={<PackageDetail />}
        />
        <Route
          element={
            <RequireAuth description="Your profile is only visible when you're signed in." />
          }
        >
          <Route path="profile" element={<Profile />} />
        </Route>
        <Route
          element={<RequireAuth description="API tokens are scoped to your account." />}
        >
          <Route path="tokens" element={<Tokens />} />
        </Route>
        <Route path="about" element={<About />} />
        <Route
          element={
            <RequireAdmin
              signInDescription="The admin dashboard is restricted to signed-in admins."
              description="Your account is not an admin. Ask whoever runs the server to add your email to auth.initial_admins, then sign in again. The sign-in provider has to mark it as verified."
            />
          }
        >
          <Route path="admin" element={<Admin />} />
        </Route>
        <Route
          element={
            <RequireAdmin
              signInDescription="The audit log is restricted to server admins."
              description="Only server admins can read the audit log."
            />
          }
        >
          <Route path="admin/audit" element={<AdminAudit />} />
        </Route>
        <Route path="login" element={<Login />} />
        <Route path="*" element={<NotFound />} />
      </Route>
    </Routes>
  );
}
