import type { Metadata } from "next";
import { Chivo, IBM_Plex_Sans, Inter, JetBrains_Mono } from "next/font/google";
import { getLocale, getMessages, getTimeZone } from "next-intl/server";
import "./globals.css";
import { Analytics } from "@/components/analytics-provider";
import { I18nProvider } from "@/components/i18n-provider";
import { LayoutWrapper } from "@/components/layout-wrapper";
import { ThemeProvider } from "@/components/theme-provider";
import { TimeZoneSync } from "@/components/time-zone-sync";
import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AuthProvider } from "@/contexts/auth-context";
import { BrandProvider } from "@/contexts/brand-context";
import { ChatProvider } from "@/contexts/chat-context";
import { ConsoleStatusProvider } from "@/contexts/console-status-context";
import { KnowledgeFilterProvider } from "@/contexts/knowledge-filter-context";
import { SidebarOverlayProvider } from "@/contexts/sidebar-overlay-context";
import { TaskProvider } from "@/contexts/task-context";
import { UnsavedChangesProvider } from "@/contexts/unsaved-changes-context";
import { getEnabledLocales } from "@/i18n/locales";
import Providers from "./providers";

const inter = Inter({
  variable: "--font-sans",
  subsets: ["latin"],
});

const jetbrainsMono = JetBrains_Mono({
  variable: "--font-mono",
  subsets: ["latin"],
});

const chivo = Chivo({
  variable: "--font-chivo",
  subsets: ["latin"],
});

const ibmPlexSans = IBM_Plex_Sans({
  variable: "--font-ibm-plex-sans",
  subsets: ["latin"],
  weight: ["400", "500", "600", "700"],
});

export const metadata: Metadata = {
  title: "OpenRAG",
  description: "Open source RAG (Retrieval Augmented Generation) system",
};
export default async function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  const [locale, messages, timeZone] = await Promise.all([
    getLocale(),
    getMessages(),
    getTimeZone(),
  ]);

  return (
    <html lang={locale} suppressHydrationWarning>
      <body
        className={`${inter.variable} ${jetbrainsMono.variable} ${chivo.variable} ${ibmPlexSans.variable} antialiased overflow-hidden bg-white dark:bg-black`}
      >
        <I18nProvider
          locale={locale}
          messages={messages}
          timeZone={timeZone}
          enabledLocales={getEnabledLocales()}
        >
          <ThemeProvider
            attribute="class"
            defaultTheme="dark"
            enableSystem
            disableTransitionOnChange
          >
            <Providers>
              <TooltipProvider>
                <AuthProvider>
                  <Analytics />
                  <BrandProvider>
                    <TaskProvider>
                      <KnowledgeFilterProvider>
                        <ConsoleStatusProvider>
                          <ChatProvider>
                            <UnsavedChangesProvider>
                              <SidebarOverlayProvider>
                                <LayoutWrapper>{children}</LayoutWrapper>
                              </SidebarOverlayProvider>
                            </UnsavedChangesProvider>
                          </ChatProvider>
                        </ConsoleStatusProvider>
                      </KnowledgeFilterProvider>
                    </TaskProvider>
                  </BrandProvider>
                </AuthProvider>
              </TooltipProvider>
            </Providers>
          </ThemeProvider>
          <Toaster />
          <TimeZoneSync />
        </I18nProvider>
      </body>
    </html>
  );
}
