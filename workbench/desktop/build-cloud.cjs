'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');
const project = path.resolve(process.argv[2] || process.env.YUNTU_PROJECT || 'D:/云图工作台');
const requireCloud = createRequire(path.join(project,'package.json'));
const outdir = path.resolve(__dirname,'../cloud-runtime');
fs.mkdirSync(outdir,{recursive:true});
requireCloud('esbuild').buildSync({
  stdin:{contents:fs.readFileSync(path.join(__dirname,'mockup-worker.cjs'),'utf8'),
    resolveDir:path.join(project,'electron'),sourcefile:'workbench/desktop/mockup-worker.cjs'},
  platform:'node',target:'node24',
  bundle:true,format:'cjs',outfile:path.join(outdir,'upload.cjs'),legalComments:'none'
});
fs.copyFileSync(path.join(project,'server.json'),path.join(outdir,'server.json'));
