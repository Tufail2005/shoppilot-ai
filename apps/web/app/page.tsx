import { Architecture } from "./components/home/architecture";
import { Footer } from "./components/home/footer";
import { Hero } from "./components/home/hero";
import { HowItWorks } from "./components/home/how-it-works";
import { Navbar } from "./components/home/navbar";
import { getApiHealth } from "@/lib/api";
import { navigationAccount } from "@/lib/customer-session";
import styles from "./public-page.module.css";

export default async function Home() {
  const me = await navigationAccount();
  let apiStatus = "offline";

  try {
    const health = await getApiHealth();
    apiStatus = health.status;
  } catch {
    apiStatus = "offline";
  }

  return (
    <main className={`${styles.page} min-h-screen overflow-x-hidden bg-[#f7f5f0] text-[#171717]`}>
      <Navbar me={me} publicPage />
      <Hero workspace={me?.role === "admin" ? "/dashboard" : me?.role === "customer" ? "/chat" : undefined} />
      <HowItWorks />
      <Architecture />
      <Footer apiStatus={apiStatus} />
    </main>
  );
}
