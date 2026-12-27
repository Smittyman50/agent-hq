import { Routes } from '@angular/router';
import { ChatPage } from './chat.page';
import { SettingsLayout } from './settings';
import { RequestsHome, RequestsLayout } from './requests';
import { ReportsLayout } from './reports';
import { LoginPage } from './login.page';
import { authGuard } from './session';

/** Settings pages ask before unsaved changes are lost. */
const canDeactivate = [(page: { leave?(): boolean }) => page.leave?.() ?? true];

// Pages other than the chat are loaded when opened, to keep the first load small. If a page's
// file is gone because Agent HQ was updated, app.config.ts reloads the app.
export const routes: Routes = [
  { path: 'login', component: LoginPage },
  { path: '', pathMatch: 'full', redirectTo: 'chat' },
  { path: 'chat', component: ChatPage, canActivate: [authGuard] },
  { path: 'chat/:id', component: ChatPage, canActivate: [authGuard] },
  { path: 'board', loadComponent: () => import('./board.page').then(m => m.BoardPage), canActivate: [authGuard] },
  {
    path: 'reports', component: ReportsLayout, canActivate: [authGuard], children: [
      { path: '', pathMatch: 'full', redirectTo: 'live' },
      { path: 'live', loadComponent: () => import('./activity.page').then(m => m.ActivityPage) },
      { path: 'history', loadComponent: () => import('./usage.page').then(m => m.UsagePage) },
      { path: 'budgets', loadComponent: () => import('./budgets.page').then(m => m.BudgetsPage) },
      { path: 'sentry', loadComponent: () => import('./sentry.page').then(m => m.SentryPage) },
    ],
  },
  { path: 'activity', redirectTo: 'reports/live' },
  { path: 'schedules', loadComponent: () => import('./schedules.page').then(m => m.SchedulesPage), canActivate: [authGuard] },
  {
    path: 'requests', component: RequestsLayout, canActivate: [authGuard], children: [
      { path: '', pathMatch: 'full', component: RequestsHome },
      { path: 'approvals', loadComponent: () => import('./requests.page').then(m => m.ApprovalsInbox) },
      { path: 'goals', loadComponent: () => import('./requests.page').then(m => m.GoalsInbox) },
      { path: 'skills', loadComponent: () => import('./requests.page').then(m => m.SkillsInbox) },
      { path: 'profile', loadComponent: () => import('./requests.page').then(m => m.ProfileInbox) },
      { path: 'knowledge', loadComponent: () => import('./requests.page').then(m => m.KnowledgeInbox) },
      { path: 'subagents', loadComponent: () => import('./requests.page').then(m => m.SubagentInbox) },
    ],
  },
  {
    path: 'settings', component: SettingsLayout, canActivate: [authGuard], children: [
      { path: '', pathMatch: 'full', redirectTo: 'agents' },
      { path: 'agents', loadComponent: () => import('./agents.page').then(m => m.AgentsPage), canDeactivate },
      { path: 'models', loadComponent: () => import('./models.page').then(m => m.ModelsPage), canDeactivate },
      { path: 'subagents', loadComponent: () => import('./subagents.page').then(m => m.SubagentsPage), canDeactivate },
      { path: 'usage', redirectTo: '/reports/history' },  // moved to Reports
      { path: 'memory', loadComponent: () => import('./memory.page').then(m => m.MemoryPage), canDeactivate },
      { path: 'skills', loadComponent: () => import('./skills.page').then(m => m.SkillsPage), canDeactivate },
      { path: 'knowledge', loadComponent: () => import('./knowledge.page').then(m => m.KnowledgePage), canDeactivate },
      { path: 'learning', loadComponent: () => import('./learning.page').then(m => m.LearningPage), canDeactivate },
      { path: 'evals', loadComponent: () => import('./evals.page').then(m => m.EvalsPage), canDeactivate },
      { path: 'profile', loadComponent: () => import('./profile.page').then(m => m.ProfilePage), canDeactivate },
      { path: 'voice', loadComponent: () => import('./voice.page').then(m => m.VoicePage), canDeactivate },
      { path: 'tools', loadComponent: () => import('./tools.page').then(m => m.ToolsPage), canDeactivate },
      { path: 'resources', loadComponent: () => import('./resources.page').then(m => m.ResourcesPage), canDeactivate },
      { path: 'events', loadComponent: () => import('./events.page').then(m => m.EventsPage), canDeactivate },
      { path: 'notifications', loadComponent: () => import('./notifications.page').then(m => m.NotificationsPage), canDeactivate },
      { path: 'system', loadComponent: () => import('./system.page').then(m => m.SystemPage), canDeactivate },
      { path: 'security', loadComponent: () => import('./security.page').then(m => m.SecurityPage), canDeactivate },
    ],
  },
  // Old addresses (bookmarks) from before Settings existed.
  ...['agents', 'models', 'memory', 'tools', 'events', 'system'].map(p => ({ path: p, redirectTo: `settings/${p}` })),
  { path: '**', redirectTo: 'chat' },
];
