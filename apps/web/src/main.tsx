import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import App from './App.tsx';
import Experience from './Experience.tsx';
import './styles.css';

const operator = new URLSearchParams(window.location.search).get('mode') === 'operator';
createRoot(document.getElementById('root')!).render(<StrictMode>{operator ? <App /> : <Experience />}</StrictMode>);
