export const protectedRoutes = [
  '/dashboard',
  '/accounts',
  '/leads',
  '/messages',
  '/campaigns',
  '/edit-profile',
  '/metrics',
  '/warmup',
  '/settings',
  '/admin',
];

export const authRoutes = ['/login'];

export const navigationItems = [
  {
    href: '/dashboard',
    label: 'Panel',
    shortLabel: 'Home',
  },
  {
    href: '/accounts',
    label: 'Cuentas',
    shortLabel: 'IG',
  },
  {
    href: '/leads',
    label: 'Leads',
    shortLabel: 'CRM',
  },
  {
    href: '/messages',
    label: 'Mensajes',
    shortLabel: 'DM',
  },
  {
    href: '/campaigns',
    label: 'Campañas',
    shortLabel: 'Ops',
  },
  {
    href: '/edit-profile',
    label: 'Editar perfil',
    shortLabel: 'Edit',
  },
  {
    href: '/metrics',
    label: 'Metricas',
    shortLabel: 'Stats',
  },
  {
    href: '/warmup',
    label: 'Warmup',
    shortLabel: 'Heat',
  },
  {
    href: '/settings',
    label: 'Settings',
    shortLabel: 'Admin',
  },
];

export const pageMeta = {
  '/dashboard': {
    title: 'Panel',
    description: '',
  },
  '/accounts': {
    title: 'Cuentas',
    description: '',
  },
  '/leads': {
    title: 'Leads',
    description: '',
  },
  '/messages': {
    title: 'Messages',
    description: '',
  },
  '/campaigns': {
    title: 'Campañas',
    description: '',
  },
  '/edit-profile': {
    title: 'Editar perfil',
    description: '',
  },
  '/metrics': {
    title: 'Metricas',
    description: '',
  },
  '/warmup': {
    title: 'Warmup',
    description: '',
  },
  '/settings': {
    title: 'Settings',
    description: '',
  },
};

export function getSafeRedirectPath(nextPath) {
  if (typeof nextPath !== 'string') {
    return '/dashboard';
  }

  if (!nextPath.startsWith('/') || nextPath.startsWith('//')) {
    return '/dashboard';
  }

  return nextPath;
}
