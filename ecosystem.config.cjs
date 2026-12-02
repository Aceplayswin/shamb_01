const path = require('path');

const root = __dirname;

function nextApp(name, directory, port) {
  return {
    name,
    cwd: path.join(root, directory),
    script: path.join(root, directory, 'node_modules', 'next', 'dist', 'bin', 'next'),
    args: `start -H 127.0.0.1 -p ${port}`,
    interpreter: 'node',
    env: {
      NODE_ENV: 'production',
      NEXT_TELEMETRY_DISABLED: '1',
    },
    autorestart: true,
    max_memory_restart: '600M',
    time: true,
  };
}

module.exports = {
  apps: [
    {
      // Product API: Django over ASGI (HTTP + WebSockets on /ws).
      name: 'ranamatch-api',
      cwd: path.join(root, 'dollara', 'api'),
      script: path.join(root, 'dollara', 'api', '.venv', 'bin', 'daphne'),
      args: '-b 127.0.0.1 -p 5000 config.asgi:application',
      interpreter: 'none',
      env: {
        NODE_ENV: 'production',
        PORT: '5000',
        PYTHONUNBUFFERED: '1',
      },
      autorestart: true,
      max_memory_restart: '900M',
      kill_timeout: 10000,
      time: true,
    },
    {
      // Super Admin API: Django over WSGI. Threads let it answer a product's
      // config request while one of its own requests is waiting on that product.
      name: 'ranamatch-superadmin-api',
      cwd: path.join(root, 'super_admin', 'api'),
      script: path.join(root, 'super_admin', 'api', '.venv', 'bin', 'gunicorn'),
      args: 'config.wsgi:application --bind 127.0.0.1:8000 --workers 2 --threads 4 --timeout 120',
      interpreter: 'none',
      env: {
        NODE_ENV: 'production',
        PORT: '8000',
        PYTHONUNBUFFERED: '1',
      },
      autorestart: true,
      max_memory_restart: '600M',
      kill_timeout: 10000,
      time: true,
    },
    nextApp('ranamatch-web', 'dollara/web', 3000),
    nextApp('ranamatch-superadmin-web', 'super_admin/web', 3001),
    nextApp('ranamatch-admin', 'dollara/admin', 3002),
    nextApp('ranamatch-affiliate', 'dollara/affiliate', 3003),
    nextApp('ranamatch-agent', 'dollara/agent', 3004),
  ],
};
