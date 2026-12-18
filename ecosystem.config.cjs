module.exports = {
  apps: [
    {
      name: "model-bot-broker",
      script: ".venv/bin/model-bot-broker",
      cwd: "/opt/model-bot",
      autorestart: true,
      max_restarts: 10,
      env: { BASE_DATA_DIR: "/var/lib/model-bot" },
    },
    {
      name: "model-bot-control",
      script: ".venv/bin/model-bot-control",
      cwd: "/opt/model-bot",
      autorestart: true,
      max_restarts: 10,
      env: { BASE_DATA_DIR: "/var/lib/model-bot" },
    },
    {
      name: "model-bot-dashboard",
      script: ".venv/bin/model-bot-dashboard",
      cwd: "/opt/model-bot",
      autorestart: true,
      max_restarts: 10,
      env: {
        BASE_DATA_DIR: "/var/lib/model-bot",
        DASHBOARD_HOST: "127.0.0.1",
        DASHBOARD_PORT: "8091",
      },
    },
  ],
};
