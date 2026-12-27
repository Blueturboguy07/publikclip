import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import { setupReport } from './report'
import './styles.css'

setupReport({
  bg: 'var(--panel)', surface: 'var(--panel-2)', text: 'var(--text)', muted: 'var(--dim)', line: 'var(--line)', font: 'var(--body)'
})

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
)
