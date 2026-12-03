export function dashboardCurrent(pathname: string, href: string) {
  if (pathname === href) return "page";
  if (href !== "/dashboard" && pathname.startsWith(`${href}/`)) return "location";
}
