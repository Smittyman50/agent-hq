import { Routes } from '@angular/router';
import { AgentsPage } from './agents.page';
import { ChatPage } from './chat.page';
import { ToolsPage } from './tools.page';
import { EventsPage } from './events.page';
import { SystemPage } from './system.page';
import { ModelsPage } from './models.page';
import { SettingsLayout } from './settings';
import { LearningPage } from './learning.page';
import { EvalsPage } from './evals.page';
import { KnowledgePage } from './knowledge.page';
import { ProfilePage } from './profile.page';
import { SchedulesPage } from './schedules.page';
import { ApprovalsInbox, GoalsInbox, SkillsInbox, SubagentInbox, ProfileInbox, KnowledgeInbox } from './requests.page';
import { BoardPage } from './board.page';
import { RequestsHome, RequestsLayout } from './requests';
import { SubagentsPage } from './subagents.page';
import { UsagePage } from './usage.page';
import { ReportsLayout } from './reports';
import { LoginPage } from './login.page';
import { SecurityPage } from './security.page';
import { SkillsPage } from './skills.page';
import { authGuard } from './session';

export const routes: Routes = [
  { path: 'login', component: LoginPage },
  { path: '', pathMatch: 'full', redirectTo: 'chat' },
  { path: 'chat', component: ChatPage, canActivate: [authGuard] },
  { path: 'chat/:id', component: ChatPage, canActivate: [authGuard] },
  { path: 'board', component: BoardPage, canActivate: [authGuard] },
  {
    path: 'reports', component: ReportsLayout, canActivate: [authGuard], children: [
      { path: '', pathMatch: 'full', redirectTo: 'live' },
      // Loaded when opened: keeps the main bundle under its budget.
      { path: 'live', loadComponent: () => import('./activity.page').then(m => m.ActivityPage) },
      { path: 'history', component: UsagePage },
      { path: 'budgets', loadComponent: () => import('./budgets.page').then(m => m.BudgetsPage) },
      { path: 'sentry', loadComponent: () => import('./sentry.page').then(m => m.SentryPage) },
    ],
  },
  { path: 'activity', redirectTo: 'reports/live' },
  { path: 'schedules', component: SchedulesPage, canActivate: [authGuard] },
  {
    path: 'requests', component: RequestsLayout, canActivate: [authGuard], children: [
      { path: '', pathMatch: 'full', component: RequestsHome },
      { path: 'approvals', component: ApprovalsInbox },
      { path: 'goals', component: GoalsInbox },
      { path: 'skills', component: SkillsInbox },
      { path: 'profile', component: ProfileInbox },
      { path: 'knowledge', component: KnowledgeInbox },
        { path: 'subagents', component: SubagentInbox },
    ],
  },
  {
    path: 'settings', component: SettingsLayout, canActivate: [authGuard], children: [
      { path: '', pathMatch: 'full', redirectTo: 'agents' },
      { path: 'agents', component: AgentsPage },
      { path: 'models', component: ModelsPage },
      { path: 'subagents', component: SubagentsPage },
      { path: 'usage', redirectTo: '/reports/history' },  // moved to Reports
      { path: 'memory', loadComponent: () => import('./memory.page').then(m => m.MemoryPage) },
      { path: 'skills', component: SkillsPage },
      { path: 'knowledge', component: KnowledgePage },
      { path: 'learning', component: LearningPage },
      { path: 'evals', component: EvalsPage },
      { path: 'profile', component: ProfilePage },
      { path: 'tools', component: ToolsPage },
      // Loaded when opened: keeps the main bundle under its budget.
      { path: 'resources', loadComponent: () => import('./resources.page').then(m => m.ResourcesPage) },
      { path: 'events', component: EventsPage },
      { path: 'notifications', loadComponent: () => import('./notifications.page').then(m => m.NotificationsPage) },
      { path: 'system', component: SystemPage },
      { path: 'security', component: SecurityPage },
    ],
  },
  // Old addresses (bookmarks) from before Settings existed.
  ...['agents', 'models', 'memory', 'tools', 'events', 'system'].map(p => ({ path: p, redirectTo: `settings/${p}` })),
  { path: '**', redirectTo: 'chat' },
];
