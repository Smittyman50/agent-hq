import { ApplicationConfig, inject, provideAppInitializer, provideBrowserGlobalErrorListeners } from '@angular/core';
import { provideHttpClient, withInterceptors } from '@angular/common/http';
import { NavigationError, provideRouter, withNavigationErrorHandler } from '@angular/router';
import { routes } from './app.routes';
import { Session, authInterceptor } from './session';

/** Pages are loaded when opened, under file names that change with every build. A tab left open
 * across an update asks for files that are gone, so load the new app at the page you wanted
 * (once: if it still fails, it isn't that). */
function reloadIfUpdated(e: NavigationError) {
  if (!/dynamically imported module|importing a module script/i.test(String(e.error?.message ?? e.error))) return;
  try {
    const last = Number(sessionStorage.getItem('hq-reloaded') ?? 0);
    if (Date.now() - last < 30_000) return;
    sessionStorage.setItem('hq-reloaded', String(Date.now()));
  } catch { return; }  // no storage to remember it by: don't risk reloading in a loop
  location.assign(e.url);
}

export const appConfig: ApplicationConfig = {
  providers: [
    provideBrowserGlobalErrorListeners(),
    provideRouter(routes, withNavigationErrorHandler(reloadIfUpdated)),
    provideHttpClient(withInterceptors([authInterceptor])),
    provideAppInitializer(() => inject(Session).load()),
  ],
};
