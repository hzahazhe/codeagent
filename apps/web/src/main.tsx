import React from "react";
import ReactDOM from "react-dom/client";
import { App } from "./app/router";
import { Providers } from "./app/providers";
import "./shared/styles/global.css";

const root = ReactDOM.createRoot(document.getElementById("root")!);

root.render(
  <React.StrictMode>
    <Providers>
      <App />
    </Providers>
  </React.StrictMode>,
);