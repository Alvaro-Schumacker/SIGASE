// Build da Vercel: compila a tela nova (web/) e monta public/ só com o que pode ser público.
// O .env, o server.py e o resto do projeto nunca entram em public/.
import { execSync } from 'node:child_process';
import { copyFileSync, cpSync, mkdirSync, rmSync } from 'node:fs';

const run = (cmd, cwd) => execSync(cmd, { cwd, stdio: 'inherit' });
run('npm ci', 'web');
run('npm run build', 'web');

rmSync('public', { recursive: true, force: true });
mkdirSync('public/classico', { recursive: true });
cpSync('web/dist', 'public', { recursive: true }); // tela nova: index.html + app/
copyFileSync('index.html', 'public/classico/index.html'); // versão clássica em /classico/
copyFileSync('app.js', 'public/app.js');
copyFileSync('styles.css', 'public/styles.css');
cpSync('assets', 'public/assets', { recursive: true }); // brasão, ícones, logos
console.log('public/ pronto.');
